# Contribuir

`cawbase-content-engine` es un producto independiente de CAWbase: no contiene lógica de CAWbase ni conoce
organizaciones, proyectos ni membresías. `README.md` en inglés; el resto de la documentación, en español;
identificadores de código en inglés.

## Proceso

1. **Contrato antes que código.** Cada feature empieza documentando su contrato y su matriz de aceptación
   (`docs/features/`, `docs/decisions/`). No se implementa sin contrato revisado.
2. Implementación con pruebas reales sobre **PostgreSQL y SQLite** (sin dobles de persistencia).
3. La documentación describe el código real: «propuesto» pasa a «implementado» solo con código y pruebas.
4. Se distingue siempre especificado ≠ implementado ≠ probado (macOS / Linux local / GitHub Actions) ≠ aceptado.
   Un *skip* no es una aprobación. Solo el mantenedor acepta una feature.

## Entorno y checks

Ver [`docs/development.md`](docs/development.md). Antes de abrir un pull request:

```bash
uv sync --python 3.13 --group dev
uv run ruff check .
uv run ruff format --check src tests examples scripts
uv run mypy
uv run pytest -q -rs
uv run pytest -m dist -q
python scripts/check_doc_links.py
```

Las pruebas de PostgreSQL usan un servidor descartable (`CCE_TEST_POSTGRES_URL`, con `CCE_REQUIRE_POSTGRES=1`) y
bases `cce_t_*` propias; nunca una base existente.

## Reglas

- Sin efectos al importar (conexiones, migraciones, logging global, carga de modelos o del entorno).
- Sin secretos, datos reales, pesos de modelos ni benchmarks sin licencia en Git, en logs o en artefactos.
- Sin reescribir el historial publicado.
- Vulnerabilidades: ver [`SECURITY.md`](SECURITY.md), nunca en un issue público.

## Licencia

Al contribuir aceptás que tu aporte se distribuya bajo la [Apache License 2.0](LICENSE) (sección 5).
