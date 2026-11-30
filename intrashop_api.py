"""API LAN para IntraShop. Comparte la SQLite y el flujo de ventas del POS."""
from __future__ import annotations

import base64
import json
import logging
import mimetypes
import os
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException, Depends, Request, Response, BackgroundTasks
from pos_auth import require_config
import intrashop_checkout_store as checkout_store
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from core.settings import settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/tienda", tags=["IntraShop"])
DB_PATH = settings.db_path
API_KEY = settings.api_key
MEDIA_DIR = Path(DB_PATH).resolve().parent / "intrashop_media"
_jobs: dict[str, dict] = {}
_jobs_lock = threading.RLock()
_checkout_lock = threading.Lock()
_cancel_events: dict[str, threading.Event] = {}
_reconcile_lock = threading.Lock()
_reconciling: set[str] = set()


def _auth(x_api_key: str | None) -> None:
    import secrets
    from services.pos_device_credentials import autorizado, modo_estricto
    from services.lan_https import habilitado
    with _connect() as conn:
        if x_api_key and x_api_key.startswith("posd_"):
            if habilitado() and autorizado(conn, x_api_key):
                return
            raise HTTPException(401, "Terminal no autorizada")
        if modo_estricto(conn):
            raise HTTPException(401, "Vinculá esta caja mediante un código de POS Server.")
    if not API_KEY or not x_api_key or not secrets.compare_digest(x_api_key, API_KEY):
        raise HTTPException(status_code=401, detail="API key inválida")


@contextmanager
def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        yield conn
    finally:
        conn.close()


def _ensure_schema() -> None:
    """Migración aditiva; conserva datos y funciona con bases ya instaladas."""
    with _connect() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(productos)")}
        if "disponible_tienda" not in cols:
            conn.execute("ALTER TABLE productos ADD COLUMN disponible_tienda INTEGER NOT NULL DEFAULT 0")
        if "imagen_tienda" not in cols:
            conn.execute("ALTER TABLE productos ADD COLUMN imagen_tienda TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_productos_tienda ON productos(disponible_tienda, stock_actual)")
        checkout_store.ensure_schema(conn)
        conn.commit()


def _qr_surcharge_percent(conn: sqlite3.Connection) -> Decimal:
    """Recargo QR vigente: la configuración de SQLite prevalece sobre .env."""
    raw = None
    try:
        row = conn.execute("SELECT valor FROM config WHERE clave='RECARGO'").fetchone()
        if row is not None:
            raw = row[0]
    except sqlite3.Error:
        pass
    if raw is None or str(raw).strip() == "":
        raw = settings.recargo_porcentaje
    try:
        return max(Decimal("0"), Decimal(str(raw).replace(",", ".")))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _qr_price(base: object, percent: Decimal) -> float:
    amount = Decimal(str(base or 0))
    return float((amount * (Decimal("1") + percent / Decimal("100"))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    ))


def _product(row: sqlite3.Row) -> dict:
    p = dict(row)
    p["disponible_tienda"] = bool(p.get("disponible_tienda", 0))
    p["imagen_url"] = f"/tienda/productos/{p['id']}/imagen" if p.get("imagen_tienda") else ""
    if p.get("imagen_tienda", "").startswith("https://"):
        p["imagen_url"] = p["imagen_tienda"]
    p.pop("imagen_tienda", None)
    return p


class ProductStoreUpdate(BaseModel):
    disponible: bool
    imagen_base64: str | None = None
    imagen_nombre: str = "producto.jpg"
    imagen_url: str | None = None


class CartItem(BaseModel):
    producto_id: int
    cantidad: int = Field(gt=0, le=50)


class CheckoutIn(BaseModel):
    totem_id: str | None = Field(default=None, max_length=64)
    items: list[CartItem] = Field(min_length=1, max_length=50)


def _load_cart(items: list[CartItem]) -> tuple[list[dict], float]:
    """Calcula importes desde el servidor con una única lectura de recargo."""
    ids = [i.producto_id for i in items]
    if len(set(ids)) != len(ids):
        raise HTTPException(400, "Hay productos duplicados en el carrito")
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT id, codigo, descripcion, precio_lista, stock_actual, disponible_tienda FROM productos WHERE id IN ({','.join('?' for _ in ids)})",
            ids,
        ).fetchall()
        surcharge = _qr_surcharge_percent(conn)
    by_id = {int(r["id"]): r for r in rows}
    cart, total = [], Decimal("0.00")
    for item in items:
        p = by_id.get(item.producto_id)
        if not p or not p["disponible_tienda"]:
            raise HTTPException(400, f"Producto {item.producto_id} no disponible en la tienda")
        if int(p["stock_actual"]) < item.cantidad:
            raise HTTPException(409, f"Stock insuficiente para {p['descripcion']}")
        price = _qr_price(p["precio_lista"], surcharge)
        cart.append({"producto_id": int(p["id"]), "cantidad": item.cantidad,
                     "precio_unitario": price, "descripcion": p["descripcion"]})
        total += Decimal(str(price)) * item.cantidad
    return cart, float(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _finalize_sale(job_id: str, cart: list[dict], total: float) -> None:
    """Registra una única venta después de confirmar el pago; revalida stock."""
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job or job.get("sale_done") or job.get("status") != "paid":
            return
        # El estado definitivo se escribe solo después del commit.
    try:
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            checkout = conn.execute(
                "SELECT venta_id,caja_id,mp_cancel_requested FROM intrashop_checkouts WHERE id=?", (job_id,)
            ).fetchone()
            if not checkout:
                raise RuntimeError("No existe la reserva de IntraShop asociada al pago.")
            if checkout["venta_id"] is not None:
                with _jobs_lock:
                    _jobs[job_id].update(status="completed", venta_id=checkout["venta_id"], sale_done=True)
                return
            if checkout["mp_cancel_requested"]:
                # Ganó la cancelación antes de confirmar la venta; no crear
                # comanda, descontar stock ni imprimir un ticket.
                conn.rollback()
                with _jobs_lock:
                    _jobs[job_id].update(
                        status="cancel_error",
                        message="Cancelado desde el tótem; si hubo acreditación simultánea, revisar y devolver el pago.",
                    )
                return
            # La caja se fijó con la reserva, antes de crear el pago MP.
            # No imputar una venta al último turno/caja que abrió después.
            if checkout["caja_id"] is None:
                raise RuntimeError(
                    "Checkout anterior sin caja asignada: se requiere conciliación administrativa."
                )
            caja = conn.execute(
                "SELECT id FROM cajas WHERE id=? AND estado='abierta'",
                (checkout["caja_id"],),
            ).fetchone()
            if not caja:
                raise RuntimeError(
                    "La caja original del checkout está cerrada; "
                    "venta pendiente de conciliación en su caja de origen."
                )
            for item in cart:
                p = conn.execute(
                    "SELECT stock_actual, disponible_tienda, descripcion FROM productos WHERE id=?",
                    (item["producto_id"],),
                ).fetchone()
                if not p or not p["disponible_tienda"] or int(p["stock_actual"]) < item["cantidad"]:
                    raise RuntimeError(f"Stock cambiado durante el pago: {item['descripcion'] if p else item['producto_id']}")
            cur = conn.execute(
                "INSERT INTO ventas (caja_id, fecha, total, estado, metodo_pago, comprobante) VALUES (?, CURRENT_TIMESTAMP, ?, 'completada', 'mercadopago_qr', ?)",
                (int(caja["id"]), total, f"IntraShop Mercado Pago · {job_id}"),
            )
            venta_id = int(cur.lastrowid)
            for item in cart:
                pid, qty, price = item["producto_id"], item["cantidad"], item["precio_unitario"]
                row = conn.execute("SELECT stock_actual FROM productos WHERE id=?", (pid,)).fetchone()
                anterior = int(row["stock_actual"])
                nuevo = anterior - qty
                conn.execute(
                    "INSERT INTO venta_items (venta_id, producto_id, cantidad, precio_unitario, subtotal) VALUES (?,?,?,?,?)",
                    (venta_id, pid, qty, price, round(qty * price, 2)),
                )
                conn.execute("UPDATE productos SET stock_actual=?, fecha_modificacion=CURRENT_TIMESTAMP WHERE id=?", (nuevo, pid))
                conn.execute(
                    """INSERT INTO movimientos_stock
                       (producto_id, tipo, cantidad, stock_anterior, stock_nuevo, referencia_id, observaciones)
                       VALUES (?, 'venta', ?, ?, ?, ?, ?)""",
                    (pid, qty, anterior, nuevo, venta_id, f"Venta IntraShop #{venta_id}"),
                )
            from intrashop_entregas import ensure_schema, register_paid_sale
            ensure_schema(conn)
            register_paid_sale(conn, venta_id, job_id, job.get("totem_id"), job.get("totem_nombre"))
            checkout_store.set_status(conn, job_id, "completed", venta_id)
            # Solo las ventas efectivamente confirmadas crean trabajo de ticket.
            conn.execute(
                "INSERT OR IGNORE INTO intrashop_ticket_jobs(venta_id,checkout_id) VALUES (?,?)",
                (venta_id, job_id),
            )
            # La ruta real importa en instalaciones multi-caja y en tests
            # con SQLite temporal; no asumir otra DB por settings globales.
            actual_db_path = conn.execute("PRAGMA database_list").fetchone()["file"] or DB_PATH
            conn.commit()
        with _jobs_lock:
            _jobs[job_id].update(status="completed", sale_done=True, venta_id=venta_id, total=total, message="Pago confirmado y venta registrada")
        _save_internal_receipt(venta_id, cart, total, job_id)
        # Fallar al imprimir jamás revierte una venta que ya hizo COMMIT.
        try:
            from services.intrashop_ticket_service import emitir_ticket_venta
            threading.Thread(
                target=emitir_ticket_venta,
                args=(actual_db_path, venta_id, job_id, cart, total),
                daemon=True,
            ).start()
        except Exception:
            logger.exception("Venta #%s confirmada pero no se pudo iniciar su impresión", venta_id)
    except Exception as exc:
        logger.exception("No se pudo registrar la venta de IntraShop tras el pago")
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            checkout_store.set_status(conn, job_id, "uncertain")
            conn.commit()
        with _jobs_lock:
            _jobs[job_id].update(status="paid_sale_error", message=str(exc))


def _save_internal_receipt(venta_id: int, cart: list[dict], total: float, job_id: str) -> None:
    """Guarda comprobante interno cuando la configuración de caja lo solicita."""
    try:
        from core.settings import settings as cfg
        if not (cfg.facturacion_activa and cfg.facturar_auto_qr):
            return
        folder = Path(cfg.comprobantes_path)
        if not folder.is_absolute():
            folder = Path(DB_PATH).resolve().parent / folder
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"intrashop_venta_{venta_id}.txt"
        lines = [f"COMPROBANTE INTERNO · IntraShop", f"Venta POS: {venta_id}", f"Referencia: {job_id}",
                 f"Fecha: {time.strftime('%Y-%m-%d %H:%M:%S')}", ""]
        lines.extend(f"{i['descripcion']} x{i['cantidad']} · ${i['precio_unitario']:.2f}" for i in cart)
        lines.extend(["", f"TOTAL: ${total:.2f}", "Pago: Mercado Pago QR", "No es factura fiscal."])
        path.write_text("\n".join(lines), encoding="utf-8")
        with _connect() as conn:
            conn.execute("UPDATE ventas SET comprobante=? WHERE id=?", (str(path), venta_id))
            conn.commit()
    except Exception:
        logger.exception("No se pudo guardar el comprobante interno de IntraShop")


def recover_pending_tickets() -> int:
    """Al reiniciar POS Server, imprimir ventas cobradas cuyo job sigue PENDING.

    Nunca reimprime trabajos PRINTING/SENT: pudieron haber llegado a CUPS
    aunque el servidor se haya interrumpido antes de registrar la respuesta.
    """
    from services.intrashop_ticket_service import emitir_ticket_venta

    with _connect() as conn:
        checkout_store.ensure_schema(conn)
        rows = conn.execute(
            """SELECT t.venta_id,t.checkout_id,c.items_json,c.total
               FROM intrashop_ticket_jobs t
               JOIN intrashop_checkouts c ON c.id=t.checkout_id
               WHERE t.estado='pending' AND c.estado='completed'
               AND c.venta_id=t.venta_id
               ORDER BY t.venta_id LIMIT 100"""
        ).fetchall()
        database_path = conn.execute("PRAGMA database_list").fetchone()["file"] or DB_PATH
    for row in rows:
        try:
            emitir_ticket_venta(
                database_path, row["venta_id"], row["checkout_id"],
                json.loads(row["items_json"]), row["total"],
            )
        except Exception:
            logger.exception("No se pudo recuperar ticket de venta #%s", row["venta_id"])
    return len(rows)


def _cerrar_qr_checkout(checkout_id: str, pos_ext: str, store_ext: str) -> dict:
    """Cierra solo el QR de esta referencia y guarda el resultado auditable.

    La evidencia de cierre nunca equivale a evidencia de ausencia de pago.
    """
    from services.mercadopago_service import mp_service

    cierre = mp_service.cerrar_orden_referencia(
        checkout_id, pos_ext=pos_ext, store_ext=store_ext
    )
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        checkout_store.ensure_schema(conn)
        checkout_store.set_qr_close_status(conn, checkout_id, cierre["estado"])
        conn.commit()
    return cierre


def _orders_client():
    """Orders API con credenciales activas, también en recuperaciones por reinicio."""
    from services.mp_orders_v1_client import MercadoPagoOrdersV1
    return MercadoPagoOrdersV1(timeout=settings.mp_timeout_seg)


def _orders_row(checkout_id: str):
    with _connect() as conn:
        checkout_store.ensure_schema(conn)
        return conn.execute(
            "SELECT * FROM intrashop_checkouts WHERE id=?", (checkout_id,),
        ).fetchone()


def _orders_uncertain(checkout_id: str, message: str) -> dict:
    """Mantiene la reserva ante cualquier resultado no verificable."""
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT estado FROM intrashop_checkouts WHERE id=?", (checkout_id,),
        ).fetchone()
        if row and row["estado"] not in ("completed", "cancelled"):
            checkout_store.set_status(conn, checkout_id, "uncertain")
        conn.commit()
    with _jobs_lock:
        if checkout_id in _jobs and _jobs[checkout_id].get("status") not in ("completed", "cancelled"):
            _jobs[checkout_id].update(status="cancel_error", message=message)
    return {"estado": "uncertain", "message": message}


def _orders_apply_status(checkout_id: str, result: dict) -> dict:
    """Efectos transaccionales solo de estados terminales verificados por GET."""
    row = _orders_row(checkout_id)
    if not row or row["mp_api"] != "orders_v1":
        raise HTTPException(404, "Checkout Orders API inexistente")
    if row["estado"] == "completed":
        return {"estado": "completed", "venta_id": row["venta_id"]}
    if row["estado"] == "cancelled":
        return {"estado": "cancelled"}
    state = result.get("estado", "uncertain")
    if state == "approved":
        cart = json.loads(row["items_json"])
        with _jobs_lock:
            job = _jobs.setdefault(checkout_id, {})
            job.update(
                status="paid", sale_done=False,
                totem_id=row["totem_id"],
                totem_nombre=job.get("totem_nombre"),
                total=row["total"], items=cart,
            )
        _finalize_sale(checkout_id, cart, row["total"])
        after = _orders_row(checkout_id)
        if after and after["estado"] == "completed":
            return {"estado": "completed", "venta_id": after["venta_id"]}
        return _orders_uncertain(
            checkout_id, "Pago acreditado; no se pudo registrar la venta. Reserva retenida."
        )
    if state in ("cancelled", "expired"):
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT estado,venta_id,mp_order_id FROM intrashop_checkouts WHERE id=?",
                (checkout_id,),
            ).fetchone()
            if not current or current["venta_id"] is not None or current["estado"] == "completed":
                return {"estado": "completed", "venta_id": current["venta_id"] if current else None}
            if current["mp_order_id"] != result.get("order_id"):
                conn.rollback()
                return {"estado": "uncertain", "message": "El identificador de la orden cambió"}
            checkout_store.set_status(conn, checkout_id, "cancelled")
            checkout_store.set_qr_close_status(conn, checkout_id, "closed")
            conn.commit()
        with _jobs_lock:
            if checkout_id in _jobs:
                _jobs[checkout_id].update(
                    status="cancelled", message="Orden Mercado Pago cancelada o expirada."
                )
        return {"estado": "cancelled", "motivo": state}
    return {"estado": state, "message": result.get("motivo", "Orden pendiente de verificar")}


def _orders_crear_y_persistir(checkout_id: str) -> dict:
    """Reintento idempotente: mismo carrito, referencia y clave de operación."""
    row = _orders_row(checkout_id)
    if not row or row["mp_api"] != "orders_v1":
        return {"estado": "uncertain", "motivo": "Checkout Orders API inexistente"}
    if row["mp_order_id"]:
        return {"estado": "created", "order_id": row["mp_order_id"]}
    # Evita recrear después de que MP pudiera haber expirado su ventana
    # de idempotencia. Pedidos antiguos requieren revisión manual.
    if int(time.time()) - int(row["created_at"]) > 600:
        return {"estado": "uncertain", "motivo": "Sin ID tras reinicio; revisión manual requerida"}
    cart = json.loads(row["items_json"])
    result = _orders_client().crear(
        checkout_id, row["pos_external_id"], cart, row["total"],
    )
    if result.get("estado") != "created":
        return result
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT estado FROM intrashop_checkouts WHERE id=?", (checkout_id,),
        ).fetchone()
        if not current or current["estado"] in ("cancelled", "completed"):
            # Aun con la respuesta creada, no se muestra QR ni se libera
            # stock hasta revisar una orden creada tras un cierre local.
            return {"estado": "uncertain", "motivo": "Checkout cerrado durante la creación"}
        checkout_store.set_mp_order_id(conn, checkout_id, result["order_id"])
        checkout_store.set_status(conn, checkout_id, "waiting")
        conn.commit()
    with _jobs_lock:
        if checkout_id in _jobs and _jobs[checkout_id].get("status") != "cancelling":
            _jobs[checkout_id].update(
                status="waiting_payment", message="Escaneá el QR asignado al tótem."
            )
    return result


def _orders_reconcile(checkout_id: str, close_pending: bool = False) -> dict:
    """Consulta siempre la order por ID. Cancela solo el ID del checkout."""
    row = _orders_row(checkout_id)
    if not row or row["mp_api"] != "orders_v1":
        raise HTTPException(404, "Checkout Orders API inexistente")
    if row["estado"] == "completed":
        return {"estado": "completed", "venta_id": row["venta_id"]}
    if row["estado"] == "cancelled":
        return {"estado": "cancelled"}
    if not row["mp_order_id"]:
        creation = _orders_crear_y_persistir(checkout_id)
        if creation.get("estado") != "created":
            return _orders_uncertain(
                checkout_id, creation.get("motivo", "Sin ID de orden verificable")
            )
        row = _orders_row(checkout_id)
    client = _orders_client()
    status = client.consultar(row["mp_order_id"], checkout_id, row["total"])
    if status.get("estado") in ("approved", "cancelled", "expired"):
        return _orders_apply_status(checkout_id, status)
    if close_pending or row["mp_cancel_requested"]:
        status = client.cancelar(row["mp_order_id"], checkout_id, row["total"])
        if status.get("estado") in ("approved", "cancelled", "expired"):
            return _orders_apply_status(checkout_id, status)
        return _orders_uncertain(
            checkout_id, "No se confirmó la cancelación de la orden por ID; reserva retenida."
        )
    return {"estado": status.get("estado", "uncertain"),
            "message": status.get("motivo", "Pago pendiente de confirmación")}


def _run_checkout_orders_v1(job_id: str, cart: list[dict], total: float) -> None:
    """Worker Orders API: creación, polling por order_id y cierre verificable."""
    try:
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT estado,mp_cancel_requested FROM intrashop_checkouts WHERE id=?",
                (job_id,),
            ).fetchone()
            if not row or row["estado"] != "reserved":
                return
            if row["mp_cancel_requested"] or _cancel_events[job_id].is_set():
                checkout_store.set_status(conn, job_id, "cancelled")
                conn.commit()
                with _jobs_lock:
                    _jobs[job_id].update(status="cancelled", message="Cancelado antes de crear el QR.")
                return
            checkout_store.set_status(conn, job_id, "creating")
            conn.commit()
        with _jobs_lock:
            _jobs[job_id].update(status="creating_order")
        creation = _orders_crear_y_persistir(job_id)
        if creation.get("estado") != "created":
            _orders_uncertain(
                job_id, creation.get("motivo", "No fue posible confirmar la creación del QR")
            )
            return
        order_id = creation["order_id"]
        client = _orders_client()
        event = _cancel_events[job_id]
        until = time.monotonic() + max(1, settings.mp_poll_timeout_seg)
        while time.monotonic() < until and not event.is_set():
            result = client.consultar(order_id, job_id, total)
            if result.get("estado") in ("approved", "cancelled", "expired"):
                _orders_apply_status(job_id, result)
                return
            event.wait(max(1, settings.mp_poll_interval_seg))
        result = client.cancelar(order_id, job_id, total)
        if result.get("estado") in ("approved", "cancelled", "expired"):
            _orders_apply_status(job_id, result)
            return
        _orders_uncertain(
            job_id, "Mercado Pago no confirmó el cierre del QR. Reserva retenida."
        )
    except Exception:
        logger.exception("Checkout Orders API fallido %s", job_id)
        _orders_uncertain(job_id, "Error del proceso QR. Revisá Mercado Pago.")


def _run_checkout(job_id: str, cart: list[dict], total: float) -> None:
    from services.mercadopago_service import mp_service
    try:
        with _jobs_lock:
            _jobs[job_id]["status"] = "creating_order"
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            checkout_store.set_status(conn, job_id, "creating")
            conn.commit()
        pos_ext = _jobs[job_id]["pos_ext"]
        store_ext = _jobs[job_id]["store_ext"]
        cancel_event = _cancel_events[job_id]
        if cancel_event.is_set():
            with _jobs_lock:
                _jobs[job_id].update(status="cancelled", message="Pedido cancelado antes de abrir el QR.")
            return
        # La creación remota puede tardar; cualquier cancelación durante
        # esta llamada se atiende inmediatamente al regresar, antes de
        # publicar el QR como disponible para el comprador.
        ok = mp_service.crear_orden(total, pos_ext=pos_ext, store_ext=store_ext, reference=job_id)
        if not ok and cancel_event.is_set():
            cierre = _cerrar_qr_checkout(job_id, pos_ext=pos_ext, store_ext=store_ext)
            with _jobs_lock:
                _jobs[job_id].update(
                    status="cancelled" if cierre["estado"] == "closed" else "cancel_error",
                    message="Pedido cancelado." if cierre["estado"] == "closed" else
                            "Cierre QR sin confirmar. Revisar Mercado Pago en administración.",
                )
            return
        if not ok:
            # Un timeout en PUT no prueba que MP no haya creado el QR.
            # Intentar cerrar únicamente si la orden remota tiene
            # exactamente la referencia de este checkout.
            cierre = _cerrar_qr_checkout(
                job_id, pos_ext=pos_ext, store_ext=store_ext
            )
            verification = mp_service.verificar_pago_referencia(job_id, total)
            if verification["estado"] == "approved":
                with _jobs_lock:
                    _jobs[job_id].update(status="paid", message="Pago confirmado tras error de creación")
                _finalize_sale(job_id, cart, total)
            else:
                with _jobs_lock:
                    _jobs[job_id].update(
                        status="cancel_error",
                        message="No se confirmó la creación del QR. "
                                f"Estado de cierre: {cierre['estado']}. "
                                "Pago incierto; reserva retenida.",
                    )
            return
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            checkout_store.set_status(conn, job_id, "waiting")
            conn.commit()
        with _jobs_lock:
            if cancel_event.is_set():
                _jobs[job_id].update(status="cancelling", message="Cerrando QR cancelado durante su creación…")
            else:
                _jobs[job_id]["status"] = "waiting_payment"
                _jobs[job_id]["message"] = "Escaneá el QR del local para pagar"
                _jobs[job_id]["qr_url"] = _jobs[job_id]["qr_url"] or ""
        # Si el cliente canceló durante el PUT, cerrar inmediatamente sin
        # esperar el ciclo de polling (que podría tardar varios minutos).
        paid = False
        if not cancel_event.is_set():
            paid = mp_service.verificar_estado(cancelar=cancel_event.is_set, cancel_event=cancel_event,
                                               pos_ext=pos_ext, reference=job_id)
        if cancel_event.is_set():
            # El usuario ya cerró el modal. Cerrar el QR de su referencia sin
            # bloquear la UI ni exigir búsqueda posterior de pagos.
            cierre = _cerrar_qr_checkout(
                job_id, pos_ext=pos_ext, store_ext=store_ext
            )
            with _jobs_lock:
                _jobs[job_id].update(
                    status="cancelled" if cierre["estado"] == "closed" else "cancel_error",
                    message="Pedido cancelado; QR cerrado." if cierre["estado"] == "closed"
                            else "Mercado Pago no confirmó el cierre; revisión administrativa necesaria.",
                )
            return
        if not paid:
            # El timeout de polling no cierra automáticamente el QR en Mercado Pago.
            cierre = _cerrar_qr_checkout(
                job_id, pos_ext=pos_ext, store_ext=store_ext
            )
            verification = mp_service.verificar_pago_referencia(job_id, total)
            confirmed = verification["estado"] == "approved"
            if confirmed:
                with _jobs_lock:
                    _jobs[job_id].update(status="paid", message="Pago confirmado; registrando venta")
                _finalize_sale(job_id, cart, total)
            else:
                with _jobs_lock:
                    # La API legacy no ofrece evidencia definitiva de
                    # ausencia de pago, aunque el DELETE haya dado 204.
                    # No liberar stock por una búsqueda de pagos vacía.
                    _jobs[job_id].update(
                        status="cancel_error",
                        message=f"QR: {cierre['estado']}. Pago sin confirmar; "
                                "reserva retenida hasta conciliación.",
                    )
            return
        # El polling del POS no basta para atribuir un pago a este checkout:
        # confirmar referencia y monto antes de registrar venta y descontar stock.
        verification = mp_service.verificar_pago_referencia(job_id, total)
        if verification["estado"] != "approved":
            with _jobs_lock:
                _jobs[job_id].update(
                    status="cancel_error",
                    message="El QR indicó un pago, pero no se pudo validar referencia y monto. "
                            "Reserva retenida hasta conciliar Mercado Pago.",
                )
            return
        if cancel_event.is_set():
            cierre = _cerrar_qr_checkout(job_id, pos_ext=pos_ext, store_ext=store_ext)
            with _jobs_lock:
                _jobs[job_id].update(
                    status="cancel_error",
                    message="Pago acreditado simultáneamente con la cancelación; revisar para devolución.",
                )
            return
        with _jobs_lock:
            _jobs[job_id].update(status="paid", message="Pago confirmado; registrando venta")
        _finalize_sale(job_id, cart, total)
    except Exception as exc:
        logger.exception("Checkout IntraShop fallido")
        with _jobs_lock:
            if _cancel_events.get(job_id) and _cancel_events[job_id].is_set():
                _jobs[job_id].update(status="cancel_error", message="No se pudo verificar la cancelación. Revisá Mercado Pago.")
            else:
                _jobs[job_id].update(status="error", message=str(exc))
    finally:
        # No liberar stock cuando el resultado de MP es incierto.
        with _jobs_lock:
            current = _jobs.get(job_id, {}).get("status")
        # Una cancelación confirmada y una expiración con cierre confirmado
        # no deben dejar reservas perpetuas. Los resultados ambiguos sí.
        persisted = {
            "completed": "completed",
            "cancelled": "cancelled",
            "expired": "cancelled",
            "error": "uncertain",
            "cancel_error": "uncertain",
            "paid_sale_error": "uncertain",
        }.get(current, "uncertain")
        if current != "completed":
            with _connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                checkout_store.set_status(conn, job_id, persisted)
                conn.commit()


def recover_interrupted_checkouts() -> int:
    """Al iniciar, inmoviliza checkouts cuyo worker ya no existe.

    Libera solo las reservas previas al primer intento remoto ('reserved').
    Los demás estados pudieron crear un QR y retienen stock hasta la
    verificación del pago por referencia.
    """
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        checkout_store.ensure_schema(conn)
        rows = conn.execute(
            "SELECT id, estado FROM intrashop_checkouts "
            "WHERE estado IN ('reserved','creating','waiting','verifying')"
        ).fetchall()
        if rows:
            conn.execute("""CREATE TABLE IF NOT EXISTS intrashop_auditoria (
                id INTEGER PRIMARY KEY AUTOINCREMENT, checkout_id TEXT NOT NULL,
                operador TEXT NOT NULL, accion TEXT NOT NULL,
                fecha TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
            for row in rows:
                # 'reserved' se guarda antes de lanzar el worker, cuyo
                # primer paso persiste 'creating' ANTES del PUT remoto.
                # El proceso anterior no llegó a intentar crear un QR.
                nuevo_estado = "cancelled" if row["estado"] == "reserved" else "uncertain"
                checkout_store.set_status(conn, row["id"], nuevo_estado)
                conn.execute(
                    "INSERT INTO intrashop_auditoria(checkout_id,operador,accion) "
                    "VALUES (?,?,?)",
                    (row["id"], "POS_SERVER_STARTUP",
                     "RECUPERACION_REINICIO_" + row["estado"].upper() +
                     ("_SIN_QR" if nuevo_estado == "cancelled" else "")),
                )
        conn.commit()
    if rows:
        logger.warning("%d checkouts interrumpidos recuperados (sin QR o a conciliar)", len(rows))
    return len(rows)


def _reconcile_signed_order_notification(checkout_id: str, order_id: str) -> None:
    """Webhook verificado: la fuente de verdad es GET Orders API, no el body."""
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT mp_order_id,mp_api FROM intrashop_checkouts WHERE id=?",
                (checkout_id,),
            ).fetchone()
        if not row or row["mp_api"] != "orders_v1" or row["mp_order_id"] != order_id:
            return
        reconcile_checkout(checkout_id, operador="MP_SIGNED_WEBHOOK")
    except Exception:
        logger.exception("No se pudo conciliar notificación Orders %s", checkout_id)


def _recover_missing_order_id_from_webhook(checkout_id: str, order_id: str) -> None:
    """La firma permite descubrir el ID, pero solo un GET lo autoriza."""
    with _reconcile_lock:
        if checkout_id in _reconciling:
            return
        _reconciling.add(checkout_id)
    try:
        row = _orders_row(checkout_id)
        if not row or row["mp_api"] != "orders_v1":
            return
        if row["mp_order_id"] and row["mp_order_id"] != order_id:
            return
        if not row["mp_order_id"]:
            verified = _orders_client().consultar(order_id, checkout_id, row["total"])
            if verified.get("estado") not in ("approved", "pending", "cancelled", "expired"):
                return
            with _connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                latest = conn.execute(
                    "SELECT estado FROM intrashop_checkouts WHERE id=?",
                    (checkout_id,),
                ).fetchone()
                if not latest or latest["estado"] in ("completed", "cancelled"):
                    return
                checkout_store.set_mp_order_id(conn, checkout_id, order_id)
                conn.commit()
        _orders_reconcile(checkout_id)
    except Exception:
        logger.exception("No se pudo recuperar order_id firmado para checkout %s", checkout_id)
    finally:
        with _reconcile_lock:
            _reconciling.discard(checkout_id)


@router.post("/webhooks/mercadopago/orders")
async def webhook_mp_orders(request: Request, background_tasks: BackgroundTasks):
    """Recibe evento firmado y agenda GET de la order. No modifica pagos por body."""
    from services.mp_orders_webhook import verify_orders_signature

    secret = os.getenv("MP_ORDERS_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise HTTPException(503, "Webhook de Orders sin firma secreta configurada")
    # Los campos firmados se verifican sin normalizarlos.
    data_id = request.query_params.get("data.id") or ""
    request_id = request.headers.get("x-request-id") or ""
    signature = request.headers.get("x-signature") or ""
    if (
        not data_id or len(data_id) > 100 or
        not verify_orders_signature(secret, data_id, request_id, signature)
    ):
        raise HTTPException(401, "Firma Mercado Pago inválida")
    raw = await request.body()
    if len(raw) > 65536:
        raise HTTPException(413, "Notificación demasiado grande")
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(400, "JSON inválido") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("type") != "order"
        or request.query_params.get("type") != "order"
        or not isinstance(payload.get("data"), dict)
        or str(payload["data"].get("id") or "") != data_id
    ):
        raise HTTPException(400, "Notificación Orders inconsistente")
    # Solo órdenes conocidas del comercio y de la nueva API. Los datos
    # indicados por MP sirven para ubicar el checkout, no para aprobarlo.
    with _connect() as conn:
        checkout_store.ensure_schema(conn)
        row = conn.execute(
            "SELECT id FROM intrashop_checkouts "
            "WHERE mp_api='orders_v1' AND mp_order_id=?",
            (data_id,),
        ).fetchone()
    if row:
        background_tasks.add_task(
            _reconcile_signed_order_notification, row["id"], data_id
        )
    else:
        # Si POS Server cayó entre POST y persistencia del order_id,
        # la firma permite ubicar por referencia. El ID se asocia
        # ÚNICAMENTE después de consultar la order con credenciales
        # y verificar importe y referencia.
        reference = str(payload["data"].get("external_reference") or "")
        if reference and len(reference) <= 64:
            with _connect() as conn:
                pending = conn.execute(
                    "SELECT id FROM intrashop_checkouts "
                    "WHERE id=? AND mp_api='orders_v1' AND mp_order_id IS NULL "
                    "AND estado NOT IN ('completed','cancelled')",
                    (reference,),
                ).fetchone()
            if pending:
                background_tasks.add_task(
                    _recover_missing_order_id_from_webhook, reference, data_id
                )
    return {"ok": True}


@router.get("/health")
def tienda_health():
    _ensure_schema()
    return {"ok": True, "service": "IntraShop"}


@router.get("/productos")
def listar_productos(termino: str = ""):
    _ensure_schema()
    with _connect() as conn:
        rows = conn.execute(
            """SELECT id, codigo, descripcion, categoria, marca, precio_lista,
                      stock_actual, disponible_tienda, imagen_tienda
               FROM productos
               WHERE disponible_tienda=1 AND stock_actual > 0
                 AND (descripcion LIKE ? OR codigo LIKE ? OR categoria LIKE ?)
               ORDER BY descripcion LIMIT 200""",
            (f"%{termino}%", f"%{termino}%", f"%{termino}%"),
        ).fetchall()
    with _connect() as conn:
        products = []
        qr_surcharge = _qr_surcharge_percent(conn)
        for row in rows:
            p = _product(row)
            p["precio_lista"] = _qr_price(p["precio_lista"], qr_surcharge)
            p["stock_actual"] = checkout_store.available(conn, p["id"])
            if p["stock_actual"] > 0:
                products.append(p)
        return products


@router.get("/productos/{producto_id}/imagen")
def imagen_producto(producto_id: int):
    _ensure_schema()
    with _connect() as conn:
        row = conn.execute("SELECT imagen_tienda FROM productos WHERE id=? AND disponible_tienda=1", (producto_id,)).fetchone()
    if not row or not row["imagen_tienda"]:
        raise HTTPException(404, "El producto no tiene imagen")
    if row["imagen_tienda"].startswith("https://"):
        raise HTTPException(404, "La imagen se sirve desde su URL HTTPS externa")
    path = Path(row["imagen_tienda"]).resolve()
    if not path.is_file() or MEDIA_DIR.resolve() not in path.parents:
        raise HTTPException(404, "Imagen no encontrada")
    return FileResponse(path, media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream")



@router.get("/admin/productos/{producto_id}")
def obtener_config_producto_tienda(producto_id: int, x_api_key: str | None = Header(default=None)):
    _auth(x_api_key)
    _ensure_schema()
    with _connect() as conn:
        row = conn.execute(
            "SELECT disponible_tienda, imagen_tienda FROM productos WHERE id=?",
            (producto_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Producto no encontrado")
    return dict(row)


@router.put("/admin/productos/{producto_id}")
def actualizar_producto_tienda(producto_id: int, body: ProductStoreUpdate, x_api_key: str | None = Header(default=None)):
    _auth(x_api_key)
    _ensure_schema()
    image_path = ""
    if body.imagen_url:
        from urllib.parse import urlparse
        parsed = urlparse(body.imagen_url.strip())
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise HTTPException(400, "Usá una URL pública HTTPS válida")
        image_path = body.imagen_url.strip()
    if body.imagen_base64:
        try:
            raw = body.imagen_base64.split(",", 1)[-1]
            data = base64.b64decode(raw, validate=True)
        except Exception as exc:
            raise HTTPException(400, "Imagen base64 inválida") from exc
        if len(data) > 5 * 1024 * 1024:
            raise HTTPException(413, "La imagen supera 5 MB")
        name = Path(body.imagen_nombre).name.lower()
        ext = Path(name).suffix
        if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
            raise HTTPException(400, "Formato permitido: JPG, PNG o WebP")
        MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        image_path = str((MEDIA_DIR / f"{producto_id}-{uuid.uuid4().hex}{ext}").resolve())
        Path(image_path).write_bytes(data)
    with _connect() as conn:
        row = conn.execute("SELECT id, imagen_tienda FROM productos WHERE id=?", (producto_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Producto no encontrado")
        if image_path:
            conn.execute("UPDATE productos SET disponible_tienda=?, imagen_tienda=? WHERE id=?",
                         (int(body.disponible), image_path, producto_id))
        else:
            conn.execute("UPDATE productos SET disponible_tienda=? WHERE id=?",
                         (int(body.disponible), producto_id))
        conn.commit()
    return {"ok": True, "producto_id": producto_id, "disponible": body.disponible,
            "imagen_url": f"/tienda/productos/{producto_id}/imagen" if image_path or row["imagen_tienda"] else ""}


class MercadoPagoServerConfig(BaseModel):
    access_token: str = Field(min_length=10)
    user_id: str = Field(min_length=1)
    enabled: bool = True


@router.put("/admin/mp-credentials")
def configurar_mp_servidor(body: MercadoPagoServerConfig,
                           operador: str = Depends(require_config)):
    """Guardar credenciales en la DB del servidor, nunca en el navegador del tótem."""
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for key, value in (
            ("ACCESS_TOKEN", body.access_token.strip()),
            ("USER_ID", body.user_id.strip()),
            ("MP_ACTIVO", "1" if body.enabled else "0"),
        ):
            conn.execute("""INSERT INTO config(clave, valor) VALUES (?,?)
                ON CONFLICT(clave) DO UPDATE SET valor=excluded.valor""", (key,value))
        conn.commit()
    settings.reload()
    return {"ok":True}


@router.get("/admin/mp-status")
def estado_mp_servidor(operador: str = Depends(require_config)):
    from services.mercadopago_service import mp_service
    token, uid, _, _ = mp_service.credenciales()
    with _connect() as conn:
        checkout_store.ensure_schema(conn)
        count=conn.execute("SELECT COUNT(*) FROM intrashop_mp_bindings").fetchone()[0]
    return {"configured":bool(token and uid),"assigned_terminals":count}


class BindingIn(BaseModel):
    terminal_id: str = Field(min_length=3, max_length=64)
    terminal_type: str
    pos_external_id: str = Field(min_length=1, max_length=100)
    store_external_id: str = Field(min_length=1, max_length=100)
    qr_url: str = ""
    nombre: str = ""
    caja_id: int | None = Field(default=None, gt=0)


@router.get("/admin/mp-bindings")
def listar_bindings(operador: str = Depends(require_config)):
    with _connect() as conn:
        checkout_store.ensure_schema(conn)
        return [dict(x) for x in conn.execute("SELECT * FROM intrashop_mp_bindings ORDER BY terminal_type,nombre")]


@router.put("/admin/mp-bindings")
def asignar_binding(body: BindingIn, operador: str = Depends(require_config)):
    if body.terminal_type not in ("totem", "caja"):
        raise HTTPException(400, "Tipo de terminal inválido")
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        checkout_store.ensure_schema(conn)
        if body.terminal_type == "totem":
            from intrashop_entregas import ensure_schema as ensure_totems_schema
            ensure_totems_schema(conn)
            totem = conn.execute(
                "SELECT nombre FROM intrashop_totems WHERE id=? AND retirado=0",
                (body.terminal_id,),
            ).fetchone()
            if not totem:
                raise HTTPException(404, "El tótem no existe o fue eliminado de POS Server")
        if body.caja_id is not None:
            if body.terminal_type != "totem":
                raise HTTPException(400, "La caja de cobro se vincula únicamente a tótems")
            active = conn.execute(
                "SELECT id FROM cajas WHERE id=? AND estado='abierta'", (body.caja_id,)
            ).fetchone()
            if not active:
                raise HTTPException(409, "La caja seleccionada no está abierta")
        duplicate = conn.execute(
            "SELECT terminal_id, nombre FROM intrashop_mp_bindings "
            "WHERE pos_external_id=? AND terminal_id<>? LIMIT 1",
            (body.pos_external_id, body.terminal_id)
        ).fetchone()
        if duplicate:
            raise HTTPException(409, "Este POS de Mercado Pago ya está asignado a " +
                                (duplicate["nombre"] or duplicate["terminal_id"]))
        busy = conn.execute("""SELECT id FROM intrashop_checkouts WHERE
            pos_external_id IN (?,(SELECT pos_external_id FROM intrashop_mp_bindings WHERE terminal_id=?))
            AND estado IN ('reserved','creating','waiting','verifying','uncertain','paid') LIMIT 1""",
            (body.pos_external_id,body.terminal_id)).fetchone()
        if busy:
            raise HTTPException(409, "No se puede reasignar un QR con cobros activos")
        try:
            conn.execute("""INSERT INTO intrashop_mp_bindings
                (terminal_id,terminal_type,pos_external_id,store_external_id,qr_url,nombre,caja_id)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(terminal_id) DO UPDATE SET
                terminal_type=excluded.terminal_type,pos_external_id=excluded.pos_external_id,
                store_external_id=excluded.store_external_id,qr_url=excluded.qr_url,
                nombre=excluded.nombre,caja_id=excluded.caja_id""",
                (body.terminal_id,body.terminal_type,body.pos_external_id,
                 body.store_external_id,body.qr_url,body.nombre,body.caja_id))
            conn.commit()
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Este POS Mercado Pago ya está asignado a otra terminal")
    return {"ok": True}


@router.delete("/admin/mp-bindings/{terminal_id}")
def desvincular_binding(terminal_id: str, operador: str = Depends(require_config)):
    """Quita la asignación local sin borrar el POS ni el QR de Mercado Pago."""
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        checkout_store.ensure_schema(conn)
        row = conn.execute("SELECT pos_external_id FROM intrashop_mp_bindings WHERE terminal_id=?", (terminal_id,)).fetchone()
        if not row:
            raise HTTPException(404, "No existe la asignación")
        busy = conn.execute("""SELECT 1 FROM intrashop_checkouts WHERE pos_external_id=?
            AND estado IN ('reserved','creating','waiting','verifying','uncertain','paid') LIMIT 1""",
            (row["pos_external_id"],)).fetchone()
        if busy:
            raise HTTPException(409, "El QR tiene cobros pendientes; conciliá antes de desvincular")
        conn.execute("DELETE FROM intrashop_mp_bindings WHERE terminal_id=?", (terminal_id,))
        conn.commit()
    return {"ok": True}


@router.get("/admin/checkouts-pending")
def pending_checkouts(operador: str = Depends(require_config)):
    with _connect() as conn:
        checkout_store.ensure_schema(conn)
        return [dict(row) for row in conn.execute("""SELECT id,totem_id,pos_external_id,caja_id,
            estado,total,created_at,updated_at,qr_close_status,qr_close_checked_at,
            mp_api,mp_order_id,mp_cancel_requested FROM intrashop_checkouts
            WHERE estado NOT IN ('completed','cancelled','failed')
            ORDER BY created_at DESC LIMIT 100""")]


class AssignOriginCajaIn(BaseModel):
    caja_id: int = Field(gt=0)
    confirmacion: str


@router.post("/admin/checkouts/{checkout_id}/assign-caja")
def assign_checkout_origin_caja(
    checkout_id: str, body: AssignOriginCajaIn,
    operador: str = Depends(require_config),
):
    """Recuperación excepcional: checkout antiguo sin caja; no crea ni libera ventas.

    Solo un administrador puede fijar una caja ABIERTA, con confirmación
    explícita y auditoría. No modifica asignaciones ya existentes ni cambia
    el origen de una venta registrada. Después hay que conciliar con MP.
    """
    if body.confirmacion != "ASIGNAR CAJA A CHECKOUT ANTIGUO":
        raise HTTPException(400, "Confirmación administrativa requerida")
    with _reconcile_lock:
        if checkout_id in _reconciling:
            raise HTTPException(409, "Hay una conciliación de este checkout en curso")
        _reconciling.add(checkout_id)
    try:
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            checkout_store.ensure_schema(conn)
            row = conn.execute(
                "SELECT estado,venta_id,caja_id FROM intrashop_checkouts WHERE id=?",
                (checkout_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Checkout inexistente")
            if row["venta_id"] is not None or row["estado"] in (
                "completed", "cancelled", "failed"
            ):
                raise HTTPException(409, "El checkout ya está cerrado o tiene una venta")
            if row["caja_id"] is not None:
                raise HTTPException(409, "La caja del checkout ya está fijada y no puede cambiarse")
            if not conn.execute(
                "SELECT 1 FROM cajas WHERE id=? AND estado='abierta'",
                (body.caja_id,),
            ).fetchone():
                raise HTTPException(409, "La caja elegida no está abierta")
            conn.execute("""CREATE TABLE IF NOT EXISTS intrashop_auditoria (
                id INTEGER PRIMARY KEY AUTOINCREMENT, checkout_id TEXT NOT NULL,
                operador TEXT NOT NULL, accion TEXT NOT NULL,
                fecha TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
            conn.execute(
                "UPDATE intrashop_checkouts SET caja_id=?,updated_at=? WHERE id=? "
                "AND caja_id IS NULL AND venta_id IS NULL",
                (body.caja_id, int(time.time()), checkout_id),
            )
            conn.execute(
                "INSERT INTO intrashop_auditoria(checkout_id,operador,accion) "
                "VALUES (?,?,?)",
                (checkout_id, operador, f"ASIGNACION_CAJA_HISTORICA:{body.caja_id}"),
            )
            conn.commit()
        return {"ok": True, "caja_id": body.caja_id, "requiere_conciliacion": True}
    finally:
        with _reconcile_lock:
            _reconciling.discard(checkout_id)


class ResolveMpOrderIn(BaseModel):
    order_id: str = Field(min_length=8, max_length=64, pattern=r"^ORD[A-Za-z0-9]+$")


@router.post("/admin/checkouts/{checkout_id}/resolve-mp-order")
def resolve_mp_order_id(
    checkout_id: str, body: ResolveMpOrderIn,
    operador: str = Depends(require_config),
):
    """Recupera ID perdido solo tras GET autenticado con referencia/importe.

    Permite al administrador resolver operaciones creadas justo antes de
    una caída en la que el POST de MP no devolvió su order_id.
    """
    with _reconcile_lock:
        if checkout_id in _reconciling:
            raise HTTPException(409, "Otra conciliación ya está en curso")
        _reconciling.add(checkout_id)
    try:
        row = _orders_row(checkout_id)
        if not row or row["mp_api"] != "orders_v1":
            raise HTTPException(404, "Checkout Orders API inexistente")
        if row["estado"] in ("completed", "cancelled"):
            raise HTTPException(409, "Checkout ya finalizado")
        if row["mp_order_id"] and row["mp_order_id"] != body.order_id:
            raise HTTPException(409, "El checkout ya tiene asociada otra order")
        verification = _orders_client().consultar(body.order_id, checkout_id, row["total"])
        if verification.get("estado") not in ("approved", "pending", "cancelled", "expired"):
            raise HTTPException(409, "No se verificó la orden por ID, referencia e importe")
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT estado FROM intrashop_checkouts WHERE id=?", (checkout_id,),
            ).fetchone()
            if not current or current["estado"] in ("completed", "cancelled"):
                raise HTTPException(409, "Checkout ya finalizado durante la validación")
            checkout_store.set_mp_order_id(conn, checkout_id, body.order_id)
            conn.execute("""CREATE TABLE IF NOT EXISTS intrashop_auditoria (
                id INTEGER PRIMARY KEY AUTOINCREMENT, checkout_id TEXT NOT NULL,
                operador TEXT NOT NULL, accion TEXT NOT NULL,
                fecha TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
            conn.execute(
                "INSERT INTO intrashop_auditoria(checkout_id,operador,accion) VALUES (?,?,?)",
                (checkout_id, operador, "ASOCIACION_MANUAL_ORDER_ID_VERIFICADO"),
            )
            conn.commit()
        if verification["estado"] in ("approved", "cancelled", "expired"):
            return _orders_apply_status(checkout_id, verification)
        return {"estado": "pending", "mp_order_id": body.order_id,
                "message": "Orden asociada. Volvé a conciliar hasta confirmar su resultado."}
    finally:
        with _reconcile_lock:
            _reconciling.discard(checkout_id)


@router.post("/admin/checkouts/{checkout_id}/reconcile")
def reconcile_checkout(checkout_id: str, operador: str = Depends(require_config)):
    """Evita que la recuperación y un operador concilien el mismo checkout a la vez."""
    with _reconcile_lock:
        if checkout_id in _reconciling:
            return {"estado": "processing", "message": "Conciliación ya en curso"}
        _reconciling.add(checkout_id)
    try:
        return _reconcile_checkout_impl(checkout_id)
    finally:
        with _reconcile_lock:
            _reconciling.discard(checkout_id)


def _reconcile_checkout_impl(checkout_id: str):
    """Reconciliar pagos aprobados tras reinicio, sin liberar reservas por ausencia de respuesta."""
    with _connect() as conn:
        row = conn.execute("SELECT * FROM intrashop_checkouts WHERE id=?", (checkout_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Checkout inexistente")
    if row["estado"] == "completed":
        return {"estado":"completed","venta_id":row["venta_id"]}
    if row["estado"] in ("cancelled", "failed"):
        raise HTTPException(409, "Checkout cerrado. Requiere revisión manual; no se registra otra venta.")
    if row["mp_api"] == "orders_v1":
        return _orders_reconcile(checkout_id)
    from services.mercadopago_service import mp_service
    verification = mp_service.verificar_pago_referencia(checkout_id, row["total"])
    if verification["estado"] != "approved":
        return {"estado": "uncertain",
                "message": verification.get("motivo", "Pago sin confirmar") +
                           ". Reserva retenida para conciliación."}
    cart = json.loads(row["items_json"])
    with _jobs_lock:
        _jobs[checkout_id] = {"status":"paid","sale_done":False,"totem_id":row["totem_id"],
            "totem_nombre":None,"items":cart,"total":row["total"]}
    _finalize_sale(checkout_id,cart,row["total"])
    with _jobs_lock:
        result = _jobs[checkout_id]
    return {"estado":result["status"],"venta_id":result.get("venta_id"),
            "message":result.get("message","")}


def _recover_checkout_after_restart(checkout_id: str) -> dict:
    """Recupera un checkout sin cerrar el QR de otra referencia ni liberar stock.

    Antes y después de un cierre consulta pagos aprobados. Si Mercado Pago
    no puede probar el cobro, el estado sigue 'uncertain'.
    """
    with _reconcile_lock:
        if checkout_id in _reconciling:
            return {"estado": "processing", "message": "Conciliación en curso"}
        _reconciling.add(checkout_id)
    try:
        with _connect() as conn:
            provider = conn.execute(
                "SELECT mp_api FROM intrashop_checkouts WHERE id=?", (checkout_id,),
            ).fetchone()
        if provider and provider["mp_api"] == "orders_v1":
            return _orders_reconcile(checkout_id, close_pending=True)
        result = _reconcile_checkout_impl(checkout_id)
        if result.get("estado") != "uncertain":
            return result
        with _connect() as conn:
            row = conn.execute(
                "SELECT estado,pos_external_id,store_external_id,qr_close_status "
                "FROM intrashop_checkouts WHERE id=?",
                (checkout_id,),
            ).fetchone()
        if not row or row["estado"] != "uncertain":
            return result
        # Si MP ya confirmó el cierre anteriormente, no ejecutar otro
        # DELETE contra el POS: podría haber un checkout nuevo activo.
        if row["qr_close_status"] == "closed":
            return {**result, "qr_close_status": "closed"}
        cierre = _cerrar_qr_checkout(
            checkout_id, pos_ext=row["pos_external_id"],
            store_ext=row["store_external_id"],
        )
        # Entre la consulta inicial y el DELETE puede haberse acreditado
        # el pago. Repetir la verificación antes de terminar la recuperación.
        result = _reconcile_checkout_impl(checkout_id)
        return {**result, "qr_close_status": cierre["estado"]}
    finally:
        with _reconcile_lock:
            _reconciling.discard(checkout_id)


def reconcile_pending_after_startup() -> None:
    """Recuperación tras reinicio: conciliación + cierre dirigido por referencia.

    Nunca clasificar pagos ausentes por una búsqueda vacía; no liberar
    reservas ni restaurar stock salvo con evidencia verificable.
    """
    try:
        with _connect() as conn:
            checkout_store.ensure_schema(conn)
            ids = [row["id"] for row in conn.execute(
                "SELECT id FROM intrashop_checkouts "
                "WHERE estado IN ('uncertain','paid') ORDER BY created_at LIMIT 250"
            )]
        for checkout_id in ids:
            try:
                result = _recover_checkout_after_restart(checkout_id)
                logger.info(
                    "Recuperación inicial checkout %s: %s, cierre QR=%s",
                    checkout_id, result.get("estado"), result.get("qr_close_status", "sin_dato"),
                )
            except Exception:
                logger.exception("Error recuperando checkout %s en arranque", checkout_id)
    except Exception:
        logger.exception("No se pudo consultar la cola de conciliación inicial")


def reconcile_orders_v1_periodically(stop_event: threading.Event, interval: int = 60) -> None:
    """Resuelve órdenes inciertas sin esperar reinicio ni webhook público.

    Solo revisa checkouts Orders API fuera del worker activo; los resultados
    ambiguos conservan reserva. El lock impide conciliaciones superpuestas.
    """
    while not stop_event.wait(max(10, interval)):
        try:
            with _connect() as conn:
                checkout_store.ensure_schema(conn)
                ids = [row["id"] for row in conn.execute(
                    "SELECT id FROM intrashop_checkouts "
                    "WHERE mp_api='orders_v1' AND estado='uncertain' "
                    "ORDER BY updated_at ASC LIMIT 20"
                )]
            for checkout_id in ids:
                if stop_event.is_set():
                    return
                try:
                    result = _recover_checkout_after_restart(checkout_id)
                    logger.debug(
                        "Reconciliación periódica %s: %s",
                        checkout_id, result.get("estado"),
                    )
                except Exception:
                    logger.exception(
                        "No se pudo conciliar periódicamente checkout %s", checkout_id
                    )
        except Exception:
            logger.exception("Error consultando cola Orders API para conciliación")


class ReleaseRequest(BaseModel):
    confirmacion: str


@router.post("/admin/checkouts/{checkout_id}/release")
def release_checkout(checkout_id: str, body: ReleaseRequest, operador: str = Depends(require_config)):
    """Liberación manual auditada; rechaza pagos aprobados y QR aún abiertos.

    La API legacy no demuestra ausencia definitiva de pago. Por ello
    mantiene la confirmación explícita del operador y registra su decisión.
    """
    if body.confirmacion != "VERIFIQUE EN MERCADO PAGO QUE NO EXISTE COBRO":
        raise HTTPException(400, "Confirmación de conciliación requerida")
    with _reconcile_lock:
        if checkout_id in _reconciling:
            raise HTTPException(409, "Ya hay una conciliación de este checkout en curso")
        _reconciling.add(checkout_id)
    try:
        with _connect() as conn:
            row = conn.execute(
                "SELECT estado,total,venta_id,pos_external_id,store_external_id,qr_close_status, "
                "mp_api,mp_order_id FROM intrashop_checkouts WHERE id=?", (checkout_id,),
            ).fetchone()
        if not row:
            raise HTTPException(404, "Checkout inexistente")
        if row["estado"] != "uncertain" or row["venta_id"] is not None:
            raise HTTPException(409, "Solo se liberan reservas inciertas sin venta registrada")
        if row["mp_api"] == "orders_v1":
            if not row["mp_order_id"]:
                raise HTTPException(
                    409, "La orden no tiene ID recuperado; conciliá antes de liberar stock"
                )
            orders = _orders_client()
            resultado = orders.consultar(row["mp_order_id"], checkout_id, row["total"])
            if resultado.get("estado") == "pending":
                resultado = orders.cancelar(row["mp_order_id"], checkout_id, row["total"])
            if resultado.get("estado") in ("cancelled", "expired"):
                return {**_orders_apply_status(checkout_id, resultado),
                        "liberacion": "estado_orders_verificado"}
            if resultado.get("estado") == "approved":
                _orders_apply_status(checkout_id, resultado)
                raise HTTPException(
                    409, "Mercado Pago acreditó la orden; no se puede liberar stock"
                )
            raise HTTPException(
                409, "Mercado Pago no confirmó cancelación/expiración por ID; reserva retenida"
            )
        from services.mercadopago_service import mp_service

        antes = mp_service.verificar_pago_referencia(checkout_id, row["total"])
        if antes["estado"] == "approved":
            raise HTTPException(409, "Mercado Pago aprobó el cobro; conciliá la venta antes de liberar stock")

        if row["qr_close_status"] != "closed":
            cierre = _cerrar_qr_checkout(
                checkout_id, pos_ext=row["pos_external_id"],
                store_ext=row["store_external_id"],
            )
            if cierre["estado"] not in {"closed", "not_active"}:
                raise HTTPException(
                    409, "No se confirmó que el QR de este checkout esté cerrado o inactivo",
                )

        # Reconsultar después del intento de cierre por posibles pagos
        # aprobados en la ventana entre ambas operaciones.
        despues = mp_service.verificar_pago_referencia(checkout_id, row["total"])
        if despues["estado"] == "approved":
            raise HTTPException(409, "Pago aprobado durante el cierre; conciliá antes de liberar stock")

        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT estado,venta_id FROM intrashop_checkouts WHERE id=?",
                (checkout_id,),
            ).fetchone()
            if not current or current["estado"] != "uncertain" or current["venta_id"] is not None:
                raise HTTPException(409, "Checkout modificado durante la conciliación")
            conn.execute("""CREATE TABLE IF NOT EXISTS intrashop_auditoria (
                id INTEGER PRIMARY KEY AUTOINCREMENT, checkout_id TEXT NOT NULL,
                operador TEXT NOT NULL, accion TEXT NOT NULL,
                fecha TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
            conn.execute(
                "INSERT INTO intrashop_auditoria(checkout_id,operador,accion) VALUES (?,?,?)",
                (checkout_id, operador, "LIBERACION_MANUAL_SIN_PAGO_CONFIRMADO"),
            )
            checkout_store.set_status(conn, checkout_id, "cancelled")
            conn.commit()
        return {"ok": True, "estado": "cancelled", "liberacion": "manual_auditada"}
    finally:
        with _reconcile_lock:
            _reconciling.discard(checkout_id)


# La identidad está en POS Server; ningún cliente público puede registrar,
# renombrar o alterar IP / QR desde el navegador.
@router.post("/totems/register")
def registrar_totem_obsoleto():
    raise HTTPException(410, "El alta desde el navegador fue deshabilitada. Configurá el tótem en POS Server.")


class PairDeviceIn(BaseModel):
    codigo: str = Field(min_length=8, max_length=25)


_pair_failures: dict[str, tuple[int, int]] = {}
_pair_lock = threading.RLock()


@router.post("/totems/pair")
def emparejar_dispositivo(body: PairDeviceIn, request: Request, response: Response):
    """Canje de código local de un solo uso; cookie HttpOnly, no localStorage."""
    from services.intrashop_totem_registry import ip_cliente
    from services import intrashop_totem_auth as auth

    auth.exigir_https(request)
    origin = request.headers.get("origin", "")
    if origin and origin != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "El emparejamiento debe hacerse desde esta tienda.")
    ip = ip_cliente(request)
    now = int(time.time())
    with _pair_lock:
        fails, ts = _pair_failures.get(ip, (0, now))
        if now - ts > 600:
            fails, ts = 0, now
        if fails >= 5:
            raise HTTPException(429, "Demasiados intentos. Esperá 10 minutos.")
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        from intrashop_entregas import ensure_schema
        ensure_schema(conn)
        try:
            totem_id, token = auth.canjear_codigo(conn, ip, body.codigo, issued_tls=request.url.scheme == "https")
        except ValueError as exc:
            with _pair_lock:
                _pair_failures[ip] = (fails + 1, ts)
            raise HTTPException(403, str(exc)) from exc
        conn.commit()
    with _pair_lock:
        _pair_failures.pop(ip, None)
    response.set_cookie(
        key=auth.COOKIE, value=token, httponly=True,
        secure=request.url.scheme == "https", samesite="strict",
        max_age=auth.SESSION_TTL, path="/tienda",
    )
    return {"ok": True, "totem_id": totem_id}


def _exigir_checkout_owner(checkout_id: str, request: Request) -> None:
    """Un UUID encontrado en la red nunca es autorización para ver/cancelar QR."""
    from services.intrashop_totem_registry import ip_cliente, resolve_ip
    from services import intrashop_totem_auth as auth

    auth.exigir_https(request)
    ip = ip_cliente(request)
    with _connect() as conn:
        from intrashop_entregas import ensure_schema
        ensure_schema(conn)
        row = conn.execute(
            "SELECT totem_id FROM intrashop_checkouts WHERE id=?", (checkout_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Pedido inexistente")
        device = resolve_ip(conn, ip)
        if (not device or device["id"] != row["totem_id"] or
                not auth.autorizado(conn, ip, device["id"], request.cookies.get(auth.COOKIE), require_tls=request.url.scheme == "https")):
            raise HTTPException(403, "Dispositivo no autorizado para este pedido.")


@router.get("/totems/identity")
def identidad_totem(request: Request):
    """Resolver por IP de origen observada. No crea ni cambia nombres."""
    from intrashop_entregas import ensure_schema
    from services.intrashop_totem_registry import ip_cliente, resolve_ip

    try:
        ip = ip_cliente(request)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_schema(conn)
        checkout_store.ensure_schema(conn)
        from services import intrashop_totem_auth as auth
        from services.lan_https import habilitado
        # No confiar en headers del navegador ni recuperar sesiones sobre HTTP.
        cookie = getattr(request, "cookies", {}).get(auth.COOKIE)
        if cookie and habilitado() and request.url.scheme == "https":
            auth.recuperar_direccion(conn, ip, cookie)
        row = resolve_ip(conn, ip)
        if not row:
            return {
                "paired": False, "authorized": False, "ip": ip,
                "id": None, "nombre": None,
                "qr_assigned": False,
                "message": "Equipo sin vincular. Solicitá un código de acceso en POS Server.",
            }
        assigned = conn.execute(
            "SELECT 1 FROM intrashop_mp_bindings "
            "WHERE terminal_id=? AND terminal_type='totem' AND qr_url<>''",
            (row["id"],),
        ).fetchone()
        authorized = auth.autorizado(
            conn, ip, row["id"], getattr(request, "cookies", {}).get(auth.COOKIE),
            require_tls=habilitado(),
        )
        if authorized:
            conn.execute(
                "UPDATE intrashop_totems SET ultimo_contacto=CURRENT_TIMESTAMP,ip_address=? WHERE id=?",
                (ip, row["id"]),
            )
        conn.commit()
    return {
        "paired": True, "authorized": authorized,
        "ip": ip, "id": row["id"], "nombre": row["nombre"],
        "qr_assigned": bool(assigned),
    }


@router.post("/totems/presence")
def presencia_totem_legacy(request: Request):
    """Compatibilidad sin autorregistro; el ID opcional nunca manda sobre la IP."""
    return identidad_totem(request)


class TotemProvisionIn(BaseModel):
    cantidad: int = Field(default=1, ge=1, le=20)


class TotemLinkIpIn(BaseModel):
    ip: str = Field(min_length=3, max_length=45)


@router.get("/admin/totems")
def admin_listar_totems(incluir_eliminados: bool = False,
                        operador: str = Depends(require_config)):
    from intrashop_entregas import ensure_schema

    with _connect() as conn:
        ensure_schema(conn)
        checkout_store.ensure_schema(conn)
        conn.commit()
        return [dict(row) for row in conn.execute(
            """SELECT t.id,t.nombre,t.ip_vinculada,t.ip_address,t.ultimo_contacto,
                      t.retirado,b.pos_external_id,b.caja_id
               FROM intrashop_totems t
               LEFT JOIN intrashop_mp_bindings b
                 ON b.terminal_id=t.id AND b.terminal_type='totem'
               WHERE (?=1 OR t.retirado=0)
               ORDER BY t.id""", (int(incluir_eliminados),)
        )]


@router.get("/admin/totems/{totem_id}/resumen-eliminacion")
def admin_vista_previa_eliminar_totem(totem_id: str,
                                     operador: str = Depends(require_config)):
    from intrashop_entregas import ensure_schema
    from services.intrashop_totem_registry import resumen_retiro

    with _connect() as conn:
        ensure_schema(conn)
        checkout_store.ensure_schema(conn)
        try:
            return resumen_retiro(conn, totem_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc


@router.post("/admin/totems/{totem_id}/eliminar")
def admin_eliminar_totem(totem_id: str, operador: str = Depends(require_config)):
    """Quita de la operación y libera QR/IP local; preserva historial y MP."""
    from intrashop_entregas import ensure_schema
    from services.intrashop_totem_registry import retirar_totem

    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_schema(conn)
        checkout_store.ensure_schema(conn)
        try:
            result = retirar_totem(conn, totem_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        conn.commit()
    return {"ok": True, "totem": result}


@router.post("/admin/totems/{totem_id}/restaurar")
def admin_restaurar_totem(totem_id: str, operador: str = Depends(require_config)):
    from intrashop_entregas import ensure_schema
    from services.intrashop_totem_registry import restaurar_totem

    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_schema(conn)
        try:
            result = restaurar_totem(conn, totem_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        conn.commit()
    return {"ok": True, "totem": result}


@router.post("/admin/totems/provision")
def admin_provisionar_totems(body: TotemProvisionIn, operador: str = Depends(require_config)):
    from intrashop_entregas import ensure_schema
    from services.intrashop_totem_registry import provisionar

    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_schema(conn)
        try:
            creados = provisionar(conn, body.cantidad)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        conn.commit()
    return {"ok": True, "totems": creados}


@router.put("/admin/totems/{totem_id}/ip")
def admin_confirmar_ip(totem_id: str, body: TotemLinkIpIn,
                       operador: str = Depends(require_config)):
    from intrashop_entregas import ensure_schema
    from services.intrashop_totem_registry import vincular_ip

    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_schema(conn)
        try:
            result = vincular_ip(conn, totem_id, body.ip)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        conn.commit()
    return {"ok": True, "totem": result}


@router.delete("/admin/totems/{totem_id}/ip")
def admin_desvincular_ip(totem_id: str, operador: str = Depends(require_config)):
    from intrashop_entregas import ensure_schema
    from services.intrashop_totem_registry import desvincular_ip

    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_schema(conn)
        if not desvincular_ip(conn, totem_id):
            raise HTTPException(404, "Tótem inexistente")
        conn.commit()
    return {"ok": True}


@router.post("/checkout")
def iniciar_checkout(body: CheckoutIn, request: Request = None):
    _ensure_schema()
    # El ID que envía el navegador no da permisos: debe coincidir con la
    # IP confirmada en POS Server. request=None conserva tests directos;
    # FastAPI siempre inyecta el request real en producción.
    if request is not None:
        from services.intrashop_totem_registry import ip_cliente, resolve_ip
        try:
            ip = ip_cliente(request)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        with _connect() as conn:
            from intrashop_entregas import ensure_schema
            ensure_schema(conn)
            identified = resolve_ip(conn, ip)
        if not identified:
            raise HTTPException(403, "Esta IP no está vinculada a un tótem en POS Server.")
        if body.totem_id != identified["id"]:
            raise HTTPException(403, "El ID del tótem no coincide con la IP confirmada en POS Server.")
        from services import intrashop_totem_auth as auth
        auth.exigir_https(request)
        with _connect() as conn:
            if not auth.autorizado(conn, ip, body.totem_id, request.cookies.get(auth.COOKIE), require_tls=request.url.scheme == "https"):
                raise HTTPException(403, "Vinculá este navegador con un código temporal de POS Server.")
    cart, total = _load_cart(body.items)
    if not settings.mp_activo:
        raise HTTPException(503, "Mercado Pago está deshabilitado en la configuración del POS")
    totem_nombre = None
    if body.totem_id:
        from intrashop_entregas import ensure_schema
        with _connect() as conn:
            ensure_schema(conn)
            row = conn.execute(
                "SELECT nombre FROM intrashop_totems WHERE id=? AND retirado=0",
                (body.totem_id,),
            ).fetchone()
            if not row:
                raise HTTPException(400, "Tótem no registrado. Revisá la configuración del dispositivo.")
            totem_nombre = row["nombre"]
    if not body.totem_id:
        raise HTTPException(400, "El checkout requiere un tótem registrado")
    job_id = uuid.uuid4().hex
    # El flag se evalúa solo para nuevos checkouts. Cada pedido conserva
    # su proveedor; los pagos legacy no se migran durante una actualización.
    mp_api = "orders_v1" if os.getenv("INTRASHOP_MP_ORDERS_V1", "0").strip() == "1" else "legacy"
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            checkout_store.ensure_schema(conn)
            binding = checkout_store.reserve(
                conn, job_id, body.totem_id, cart, total, mp_api=mp_api
            )
            conn.commit()
        except ValueError as exc:
            raise HTTPException(409, str(exc))
    with _jobs_lock:
        _jobs[job_id] = {"status": "queued", "message": "Stock reservado; preparando cobro",
                         "total": total, "items": cart, "created_at": time.time(),
                         "sale_done": False, "mp_api": mp_api, "totem_id": body.totem_id,
                         "totem_nombre": totem_nombre, "caja_id": binding["caja_id"],
                         "pos_ext": binding["pos_external_id"],
                         "store_ext": binding["store_external_id"],
                         "qr_url": binding["qr_url"]}
        _cancel_events[job_id] = threading.Event()
    worker = _run_checkout_orders_v1 if mp_api == "orders_v1" else _run_checkout
    threading.Thread(target=worker, args=(job_id, cart, total), daemon=True).start()
    return {"checkout_id": job_id, "status": "queued", "total": total,
            "items": cart, "mp_api": mp_api, "caja_id": binding["caja_id"]}


@router.post("/checkout/{checkout_id}/cancel")
def cancelar_checkout(checkout_id: str, request: Request = None):
    if request is not None:
        _exigir_checkout_owner(checkout_id, request)
    with _connect() as conn:
        checkout_store.ensure_schema(conn)
        provider = conn.execute(
            "SELECT mp_api,estado FROM intrashop_checkouts WHERE id=?",
            (checkout_id,),
        ).fetchone()
    if provider and provider["mp_api"] == "orders_v1":
        if provider["estado"] == "completed":
            raise HTTPException(409, "Pago confirmado; no se puede cancelar")
        if provider["estado"] == "cancelled":
            return {"ok": True, "status": "cancelled"}
        # Persistir intención antes de avisar al worker: sobrevive reinicios.
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT estado FROM intrashop_checkouts WHERE id=?",
                (checkout_id,),
            ).fetchone()
            if not current or current["estado"] in ("completed", "cancelled"):
                raise HTTPException(409, "El checkout ya fue finalizado")
            checkout_store.request_mp_cancel(conn, checkout_id)
            conn.commit()
        with _jobs_lock:
            job = _jobs.get(checkout_id)
            if job:
                _cancel_events.setdefault(checkout_id, threading.Event()).set()
                if job.get("status") not in ("paid", "completed"):
                    job.update(status="cancelling", message="Cancelando orden por ID…")
            else:
                threading.Thread(
                    target=_recover_checkout_after_restart, args=(checkout_id,), daemon=True
                ).start()
        return {"ok": True, "status": "cancelling"}
    with _jobs_lock:
        job = _jobs.get(checkout_id)
        if not job:
            # Tras un reinicio no existe el worker que verifica/cancela el QR.
            # No liberar stock ni simular una cancelación sin consultar MP.
            with _connect() as conn:
                row = conn.execute(
                    "SELECT estado FROM intrashop_checkouts WHERE id=?", (checkout_id,)
                ).fetchone()
            if not row:
                raise HTTPException(404, "Checkout inexistente")
            if row["estado"] == "cancelled":
                return {"ok": True, "status": "cancelled"}
            raise HTTPException(
                409, "El servidor se reinició. Un administrador debe conciliar "
                     "el pago en Mercado Pago antes de cancelarlo."
            )
        if job.get("status") in {"completed", "paid", "paid_sale_error"}:
            raise HTTPException(409, "El pago ya fue confirmado; no se puede cancelar desde la tienda.")
        if job.get("status") in {"cancelled", "expired"}:
            return {"ok": True, "status": job["status"]}
        if job.get("status") in {"error", "cancel_error"}:
            # Una excepción o verificación ambigua no demuestra que MP
            # haya cerrado la orden. Nunca responder cancelación exitosa.
            raise HTTPException(
                409, "El pago o cierre del QR no está confirmado. "
                     "La reserva sigue retenida hasta conciliar Mercado Pago."
            )
        if job.get("status") == "cancelling":
            return {"ok": True, "status": "cancelling"}
    # Nunca adquirir el lock SQLite mientras se tiene _jobs_lock:
    # _finalize_sale utiliza el orden inverso dentro de su transacción.
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT estado,venta_id FROM intrashop_checkouts WHERE id=?", (checkout_id,)
        ).fetchone()
        if not current or current["venta_id"] is not None or current["estado"] == "completed":
            raise HTTPException(409, "El pago ya fue registrado; no se puede cancelar")
        checkout_store.request_mp_cancel(conn, checkout_id)
        conn.commit()
    with _jobs_lock:
        _cancel_events.setdefault(checkout_id, threading.Event()).set()
        job = _jobs.get(checkout_id)
        if job and job.get("status") not in {"completed", "paid_sale_error"}:
            job.update(status="cancelling", message="Cerrando el QR cancelado…")
    return {"ok": True, "status": "cancelling"}


@router.get("/checkout/{checkout_id}")
def estado_checkout(checkout_id: str, request: Request = None):
    if request is not None:
        _exigir_checkout_owner(checkout_id, request)
    with _jobs_lock:
        job = _jobs.get(checkout_id)
        if not job:
            with _connect() as conn:
                row = conn.execute("SELECT estado,total,venta_id,caja_id FROM intrashop_checkouts WHERE id=?", (checkout_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Checkout inexistente")
            persisted = row["estado"]
            # Nunca presentar una reserva o pago incierto como pago confirmado.
            if persisted == "completed":
                status, message = "completed", "Venta registrada"
            elif persisted == "cancelled":
                status, message = "cancelled", "Pedido cancelado"
            elif persisted == "failed":
                status, message = "error", "El cobro falló; verificá el estado antes de reintentar"
            else:
                status = "reconciliation_required"
                message = ("El servidor se reinició. El estado del pago no está confirmado. "
                           "No reintentes ni liberes stock hasta que un administrador concilie en Mercado Pago.")
            return {"status": status, "total": row["total"],
                    "venta_id": row["venta_id"], "caja_id": row["caja_id"],
                    "message": message}
        return {k: v for k, v in job.items() if k not in {"sale_done", "created_at"}}
