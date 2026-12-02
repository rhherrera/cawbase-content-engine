# Política de seguridad

## Versiones con soporte

| Versión | Estado |
|---|---|
| `0.8.0rc1` | candidata de A10 (preparada, **no** aceptada ni publicada) |
| `0.7.x` y anteriores | sin soporte de seguridad |

## Cómo informar una vulnerabilidad

**No abras un issue público** ni un pull request con detalles explotables.

Canal previsto: el **informe privado de vulnerabilidades de GitHub** del repositorio
(`Security` → `Report a vulnerability` en https://github.com/rhherrera/cawbase-content-engine).

> **Pendiente (Q-A10-01).** A la fecha de esta candidata (comprobado el 2026-12-02 con la API de GitHub) el informe
> privado de vulnerabilidades **no está habilitado** en el repositorio. Habilitarlo es un cambio de configuración de
> GitHub que decide y aplica el propietario. Hasta entonces no hay un canal privado verificable: si necesitás
> informar algo, abrí un issue **sin detalles** pidiendo un canal privado de contacto, y el mantenedor responderá por
> un medio privado.

Incluí, por el canal privado: versión, modo de uso (librería, servicio HTTP, worker), pasos para reproducir con datos
sintéticos y el impacto. **No** envíes datos reales, claves, URLs de conexión ni documentos de clientes.

## Alcance

Dentro: el paquete `cawbase-content-engine` (núcleo, servicio HTTP, migraciones, protección y restauración) y los
artefactos de referencia de `deploy/`. Fuera: dependencias de terceros (informar a su proyecto), llama.cpp, los
pesos del modelo, CAWbase y la infraestructura de cada operador.

## Prácticas del proyecto

- Claves API solo como hash; el secreto se muestra una vez. Sin secretos, URLs de conexión ni contenido en logs.
- Todo acceso a datos exige el `scope_id` del contexto autorizado.
- Las claves de protección (A06–A08) las custodia el host; el modelo nunca recibe claves ni correspondencias.
- Los artefactos se verifican por SHA-256 (`SHA256SUMS`, `release-manifest.json`) y se auditan con
  `scripts/audit_artifacts.py` antes de entregarse.
