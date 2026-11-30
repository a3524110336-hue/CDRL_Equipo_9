# RUNBOOK — Operación, diagnóstico, recuperación y rollback de CDRL

Responsable del documento: Persona 1, Jonathan Alexis Alta Bravo (M12).
Ensayo operativo que respalda las cifras: Persona 2, Marco Antonio Osorio
Hernandez (`artifacts/m12/`). Decisiones de diseño: `docs/ADR-010-ensayo-operativo-y-release.md`.

Este runbook está escrito para alguien que **no es del equipo**: cada paso dice
qué ejecutar, qué debe verse si salió bien y qué hacer si no.

## 1. Qué se opera

| Servicio (compose) | Imagen / origen | Puerto local | Datos |
| --- | --- | --- | --- |
| `postgres` | `postgres:16-alpine` | `${POSTGRES_PORT:-5432}` | volumen `postgres_data` |
| `dynamodb` | `amazon/dynamodb-local:3.3.1` (digest fijo) | `${DYNAMODB_PORT:-8000}` | volumen `dynamodb_data` |
| `dynamodb-init` | misma imagen | — | crea las tablas de `db/nosql/` |
| `app` | `Dockerfile` del repo (FastAPI) | `8001` | sin estado propio |

Rutas de la API que sirven para comprobar salud:

- `GET /lecturas?equipo=sensor-01&metrica=cpu&limite=1` → `200` y lista (puede venir vacía).
- `POST /lecturas/validar` → valida una lectura sin escribirla.

Roles de PostgreSQL (ADR-003): la API entra como `cdrl_reader` (lecturas) o
`cdrl_writer` (escrituras), nunca como administrador. Contraseñas: solo por
variables de entorno (`docs/SECRETS.md`). **Nunca** se escriben en archivos del repo.

## 2. Levantar desde cero (release)

Requisitos: Docker con Compose v2, Bash (Git Bash en Windows), Python 3.11+, `make`.

```bash
git clone https://github.com/a3524110336-hue/CDRL_Equipo_9.git
cd CDRL_Equipo_9
git checkout week-13-final          # el tag que se entrega
make setup                          # crea .venv e instala requirements.txt
make verify                         # gitleaks + Postgres/DynamoDB efímeros + pruebas
make run                            # docker compose up --build
```

`make verify` genera sus **propias** contraseñas aleatorias y un proyecto de
compose aislado (`cdrl-verify-<hex>`), y al terminar hace `docker compose down -v`
aunque falle. No toca los datos del entorno de desarrollo.

Para `make run`, exportar antes las variables de `docs/SECRETS.md` (claves
locales temporales), luego, en este orden:

```bash
docker compose up -d --wait postgres dynamodb
bash scripts/apply_migrations.sh            # idempotente: se puede repetir
bash scripts/rotate_db_passwords.sh writer reader
docker compose up -d --build app
curl -s "http://127.0.0.1:8001/lecturas?equipo=sensor-01&metrica=cpu&limite=1"
```

**Salió bien si:** `docker compose ps` muestra `postgres` como `healthy`
(es el único servicio con healthcheck), `dynamodb` y `app` como `running`, y el
`curl` responde `200`.

## 3. Operación normal

| Revisión | Comando | Esperado |
| --- | --- | --- |
| Contenedores | `docker compose ps` | los 3 servicios arriba |
| API | `curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:8001/lecturas?equipo=sensor-01&metrica=cpu&limite=1"` | `200` |
| Logs de la API | `docker compose logs --tail=50 app` | sin trazas de `base_no_disponible` |
| Logs de Postgres | `docker compose logs --tail=50 postgres` | `database system is ready to accept connections` |
| Migraciones | `bash scripts/apply_migrations.sh` | termina sin error y no cambia nada si ya estaban |

Referencia de rendimiento medida en el ensayo M12 (una corrida local, 8 clientes,
160 solicitudes): **p50 106 ms, p95 223 ms, máx. 292 ms, 0 errores**. Un p95
sostenido muy por encima de eso en la misma máquina es señal para revisar §4.
No es un SLO de producción.

## 4. Diagnóstico: síntoma → causa → comprobación → acción

| Síntoma | Causa probable | Cómo confirmarlo | Acción |
| --- | --- | --- | --- |
| `503` con `detail.codigo = base_no_disponible`, respuestas lentas (~8 s) | PostgreSQL detenido o inalcanzable | `docker compose ps postgres` → `exited`; logs de `app` | **R1** (§5) |
| `503` con `configuracion_no_disponible` | falta `CDRL_READER_PASSWORD` o `CDRL_WRITER_PASSWORD` en el entorno de `app` | `docker compose config` (no imprimir valores) | exportar las variables de `docs/SECRETS.md` y `docker compose up -d app` |
| Fallo de autenticación del rol en los logs de Postgres | contraseña del rol desincronizada | logs de `postgres`: `password authentication failed for user "cdrl_writer"` | **R4** |
| `409` con `lectura_duplicada` | la misma lectura (equipo, métrica, instante) ya existe | es un reintento de algo que ya se guardó | **no es un fallo**: no reenviar |
| `422` con `lectura_invalida` | la lectura viola el contrato (CHECK / NOT NULL) | revisar el cuerpo enviado | corregir el cliente; no tocar la base |
| `make verify` corta en gitleaks | hay un secreto en el historial | salida de gitleaks (redactada) | **R4** y avisar al equipo antes de seguir |
| Errores de DynamoDB (`ConnectTimeoutError`) en pruebas del almacén documental | `dynamodb` caído o tablas sin crear | `docker compose ps dynamodb dynamodb-init` | `docker compose up -d dynamodb dynamodb-init` |
| Faltan lecturas en el almacén documental | borrado accidental de un lote | conteo por partición contra el respaldo | **R2** |
| Lecturas con forma mezclada tras una migración | migración M07 incompleta o errónea | `python scripts/migrate_m07.py --dry-run` | **R3** |

## 5. Recuperación

### R1 — PostgreSQL detenido (ensayado en M12)

1. Confirmar: `docker compose ps postgres` → `exited`. La API sigue viva y responde `503 base_no_disponible`.
2. Arrancar **el mismo** contenedor, con su volumen: `docker compose start postgres`
   (no usar `down -v`: borra los datos).
3. Esperar a que esté listo: `docker compose ps postgres` → `healthy`.
4. Comprobar: el `GET /lecturas` de salud responde `200`. **No hace falta reiniciar la API**:
   abre una conexión nueva por solicitud.
5. Reenviar las escrituras que fallaron con `503` durante la caída. Es seguro:
   si alguna sí se había guardado, la API responde `409 lectura_duplicada` y no se duplica.
6. Verificar que no se perdió nada: conteo de lecturas del periodo antes y después.

Medido en el ensayo M12: de la orden de arranque al primer `200` pasaron
**0,315 s**; las **120** lecturas confirmadas antes de la caída seguían idénticas
después (mismo SHA-256 de contenido), **0 perdidas**; el reintento de la escritura
rechazada dio `201` y un segundo reenvío `409`. Total final: 121 filas, 121 ids distintos.

### R2 — Borrado accidental en el almacén documental (ADR-006)

`python scripts/recover_m06.py --backup-dir <directorio fuera del repo>`:
respaldo lógico por `Query`, restauración en tabla aparte, copia **solo de los
faltantes** con `attribute_not_exists(PK)`, verificación campo por campo y
auditoría `restaurar_lecturas`. Es idempotente: una segunda corrida restaura 0.

### R3 — Migración documental fallida (ADR-007)

1. `make rollback-docs` (restaura los originales de `m07-v1-a-v2` desde `cdrl_migracion_respaldo`).
2. `python scripts/migrate_m07.py --dry-run` para confirmar que no quedan documentos a medias.
3. Reintentar con `make migrate-docs` solo cuando el dry-run salga limpio.

### R4 — Credencial expuesta o desincronizada (docs/SECRETS.md)

1. Generar una clave nueva y exportarla con `read -r -s` (nunca en la línea de comandos).
2. `bash scripts/rotate_db_passwords.sh <rol>`; los GRANT no cambian.
3. Reiniciar `app` con la variable nueva: `docker compose up -d app`.
4. Si el secreto llegó a un commit: avisar al equipo, rotar **primero** y después
   limpiar el historial; `make verify` debe volver a pasar gitleaks.

## 6. Rollback de una release

Las migraciones SQL de `db/migrations/` son **solo hacia adelante** e
idempotentes; no hay migraciones de bajada. Por eso el rollback es de **código**,
no de esquema:

1. Identificar el último tag bueno: `git tag --list "week-*" --sort=-creatordate`
   (antes de M12: `week-10-final`).
2. En una carpeta limpia: `git clone … && git checkout <tag-anterior>`.
3. `docker compose up -d --build app` reutilizando los volúmenes existentes
   (**sin** `down -v`). Postgres y DynamoDB conservan sus datos.
4. Comprobar salud (§3). Si el tag nuevo agregó columnas o tablas, el código
   anterior las ignora; si las hubiera **quitado**, este rollback no basta y hay
   que restaurar desde respaldo (R2 / respaldo lógico de Postgres).
5. Para el documental: si la release corrió `migrate-docs`, ejecutar R3 antes de cambiar de código.

Criterio para hacer rollback: `make verify` falla en el tag nuevo, o la API da
`5xx` que no se explican por §4 después de 10 minutos de diagnóstico.

## 7. Requisitos de M12 ↔ evidencia

| Requisito de la consigna | Dónde se demuestra |
| --- | --- |
| Un tercero puede levantar y verificar | §2 + salida de `make verify` en la entrega (Persona 3) |
| Carga | `artifacts/m12/` — 160 solicitudes, 8 concurrentes, 0 errores |
| Fallo provocado | `artifacts/m12/` — `docker stop` de Postgres, `503 base_no_disponible` |
| Recuperación | §5 R1 — 120/120 lecturas intactas, 0 perdidas, 0,315 s |
| Seguridad | `make verify`: gitleaks sobre todo el historial; pruebas M09 de acceso y auditoría |
| Runbook con diagnóstico, recuperación y rollback | este documento, §4–§6 |
| Reportar p95, fallos y límites sin exagerar | §3, §5 y §8 |

## 8. Límites (lo que este runbook NO garantiza)

- Las cifras salen de **una sola corrida local** con Docker Compose, 8 clientes y
  una parada controlada (`docker stop -t 15`). No son una promesa de producción.
- El tiempo de recuperación (0,315 s) se mide **desde la orden de arranque**; no
  incluye el tiempo en que alguien detecta la caída.
- Durante la caída las solicitudes tardaron **~8 s** en devolver `503`, aunque
  `connect_timeout` es 3 s. La causa no está confirmada; un cliente con timeout
  menor a 8 s vería el error como timeout y no como `503`.
- No hay réplica ni failover: con Postgres caído no se pueden escribir lecturas.
- DynamoDB Local no evalúa IAM; los controles de acceso que se prueban son los del código (ADR-009).
- No se ensayó en AWS Academy Learner Lab; el respaldo oficial usado fue Docker Compose.
- El rollback de esquema no está automatizado (ver §6).
