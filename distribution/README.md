# IntraShop Suite — compilaciones para el asistente local

Esta carpeta contiene únicamente documentación. El repositorio **no incluye
instaladores binarios ni una versión Windows/Tauri lista para producción**.

El panel de **POS Server → Instalar / conectar equipos** muestra ejecutables
únicamente cuando el administrador copia una compilación real en
`distribution/builds/`. No descarga binarios arbitrarios de Internet,
no crea enlaces ficticios y no ofrece ejecutables si la carpeta está vacía.

Nombres admitidos según el perfil:
- POS caja: `Kiosmico-<versión>.exe` o `POS-<versión>.msi`.
- POS Server: `IntraShopServer-<versión>.exe` / `.msi`.
- Tótem Tauri: `IntraShop-<versión>-setup.exe` / `.msi` /
  `IntraShop-<versión>-portable.zip`.

**Descubrimiento no implica verificación de seguridad.** Un archivo local
puede tener un nombre válido y ser peligroso; el asistente solo abre la
carpeta, no ejecuta ni publica el archivo. Antes de ofrecer descargas al
cliente deben existir firmas digitales, comprobación SHA-256 independiente,
control de versiones y un canal de distribución autenticado.

El ZIP de **conexión** exportado desde POS Server incluye solo:
`conexion.json`, `intrashop-root-ca.crt`, `INSTRUCCIONES.txt`, y en
perfil Tótem el acceso web `Abrir-IntraShop.url`. Nunca es un instalador
de software ni contiene secretos. Para confiar la CA, el cliente debe
comprobar la huella mostrada por la consola física del comercio.

Arquitectura y faltantes: [Distribución unificada](../docs/distribucion-unificada.md).

## Compilación automatizada

Ejecutar **IntraShop Suite distribution** desde GitHub Actions. Genera POS y POS Server portables (ZIP) y tótem Tauri (instaladores) para Windows y Linux. El artefacto final `intrashop-suite` conserva la carpeta `distribution/builds/` que reconoce el wizard. Descargar y extraer en una instalación de confianza; no mezclar archivos de diferentes versiones. El manifiesto SHA-256 registra integridad, no sustituye una firma digital. El workflow falla si falta cualquiera de los seis builds. No publica una release ni incluye bases de datos de comercios.

El wizard permite importar directamente el ZIP `intrashop-suite` mediante **Ayuda de conexión → Importar paquete de compilaciones**. Verifica cada archivo y exige los seis perfiles/plataformas antes de sustituir el conjunto local. No ejecuta automáticamente los binarios.

## Instaladores asistidos Windows

El mismo workflow genera `Kiosmico-windows-setup.exe` e `IntraShopServer-windows-setup.exe` mediante Inno Setup 6, además de los ZIP portables. Los instaladores se ejecutan como usuario normal y crean accesos directos. Cada perfil usa una carpeta propia bajo LocalAppData. No incluyen ni borran bases de datos o certificados existentes; no migran automáticamente una instalación portable anterior. No hay publicación de release ni firma Authenticode todavía. El paquete integral exige ambos instaladores Windows.

## HTTPS sin privilegios elevados

Las nuevas instalaciones nativas Linux usan HTTPS en 8443, sin root, sudo, setcap ni cambios globales del kernel. Windows conserva 443. El puerto se registra en el perfil y en el kit, y los clientes POS y Tauri lo aceptan y conservan. Los perfiles anteriores sin puerto mantienen 443. El firewall del equipo puede requerir autorización de entrada específica para la LAN.

## Instaladores asistidos Linux

Cada build genera también `Kiosmico-linux-setup.tar.gz` o `IntraShopServer-linux-setup.tar.gz`. Extraer el paquete, abrir `Instalar.sh` como usuario normal y confirmar. El asistente usa Zenity o KDialog si están disponibles; de lo contrario muestra una confirmación de terminal. Instala bajo `~/.local/share/intrashop/apps/` y crea acceso en el menú de aplicaciones. No elimina datos ni migra instalaciones portables anteriores. Las dependencias gráficas del sistema y el firewall deben estar disponibles. El artefacto integral exige ambos paquetes Linux. Los ZIP portables se conservan. Esta primera versión admite rutas de usuario con caracteres ASCII alfanuméricos, guiones, puntos y barras.
