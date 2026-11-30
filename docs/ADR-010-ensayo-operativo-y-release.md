# ADR-010 — Ensayo operativo, runbook y release (M12)

## Estado
Aceptado. Agrega `docs/RUNBOOK.md` (Persona 1, Jonathan Alexis Alta Bravo) y
fija el contrato del ensayo de `artifacts/m12/` (Persona 2, Marco Antonio Osorio
Hernandez) y de la release `week-13-final` con su `make verify` y evidencia
(Persona 3, Jesús Alejandro Trujillo Castro).

## Contexto

M12 pide integrar CDRL y ejecutar un ensayo con **carga, fallo, recuperación,
seguridad y comunicación de límites**. Criterios: un tercero puede levantar y
verificar; el informe enlaza requisitos con pruebas; hay runbook con diagnóstico,
recuperación y rollback; se reportan p95, fallos y límites sin exagerar.

Lo que ya existía y condiciona la decisión:

- La API abre una conexión nueva a PostgreSQL por solicitud (`src/database.py`,
  `connect_timeout=3`) y traduce la caída a `503 base_no_disponible`.
- La unicidad (equipo, métrica, instante) ya rechaza duplicados con `409 lectura_duplicada`.
- `make verify` ya corre gitleaks y levanta un entorno efímero con claves aleatorias (ADR-006).
- Recuperación documental (ADR-006) y rollback de migración documental (ADR-007) ya están escritos y probados.

## Decisión

1. **Fallo a ensayar: parada de PostgreSQL**, no de DynamoDB ni de la API. Es la
   dependencia de la ruta de escritura principal y la única cuya caída cambia lo
   que ve el cliente (`503`). Se detiene con `docker stop -t 15` **solo el
   contenedor del proyecto del ensayo** (`cdrl-m12-*`) y se arranca el mismo, con su volumen.
2. **Carga moderada y reproducible**: 40 lotes de 3 `POST /lecturas` + 1 `GET`,
   con 8 clientes concurrentes; fixtures sintéticos (`edge-01`, `sensor-01`) y una
   ventana temporal nueva en cada corrida para no chocar con datos anteriores.
3. **Recuperación sin reiniciar la API.** Se comprueba que la hora de inicio de
   `app` no cambia: la recuperación depende de la conexión por solicitud, no de un reinicio.
4. **Integridad medida, no supuesta**: conteo y SHA-256 del contenido antes y
   después de la caída, más reenvío de la escritura rechazada (`201`) y un segundo
   reenvío (`409`) para probar que el reintento es seguro.
5. **Registro machine-readable** en `artifacts/m12/registro.jsonl` (una línea por
   evento y por solicitud) y resumen en JSON, con el SHA del código ensayado.
6. **Rollback de código, no de esquema**: las migraciones SQL son solo hacia
   adelante; el rollback documentado vuelve al tag anterior conservando volúmenes
   (`docs/RUNBOOK.md` §6).

## Resultado del ensayo (corrida del 29 nov 2026, commit `2ebd842`)

| Medida | Valor |
| --- | --- |
| Solicitudes / concurrencia | 160 / 8 |
| Respuestas | 120 × `201`, 40 × `200`, 0 errores |
| p50 / p95 / máx. | 105,7 / 222,7 / 291,8 ms |
| Durante la caída | `GET` y `POST` → `503 base_no_disponible` (~8,0 s cada uno) |
| Orden de arranque → primer `200` | 0,315 s |
| Lecturas antes / después / perdidas | 120 / 120 / 0 (mismo SHA-256) |
| Reintento / segundo reintento | `201` / `409 lectura_duplicada` |

Casos que cubre: **normal** (carga sin errores), **límite 1** (reintento de una
escritura rechazada durante la caída), **límite 2** (reenvío duplicado → `409`),
**fallo declarado** (PostgreSQL detenido → `503`, sin pérdida de datos).

## Alternativas descartadas

- **Herramientas de caos (Chaos Mesh, Pumba, Toxiproxy):** agregan dependencias y
  configuración que un tercero tendría que instalar; `docker stop/start` basta para el fallo elegido.
- **Matar la API en lugar de la base:** no prueba nada de los datos y la API es sin estado.
- **Carga con k6/Locust:** más realista, pero otra herramienta que instalar; el
  cliente en Python estándar corre con lo que ya pide `make setup`.
- **Ensayar en AWS Academy Learner Lab:** las sesiones caducan y no hay permisos
  para crear roles; se usó Docker Compose, que la consigna acepta como respaldo.

## Limitaciones

- Una sola corrida local; las latencias dependen de la máquina y no son un SLO.
- El tiempo de recuperación no incluye la detección de la caída.
- Los ~8 s hasta el `503` superan el `connect_timeout` de 3 s; la causa no está confirmada.
- Sin réplica ni failover: con PostgreSQL caído no hay escrituras.
- DynamoDB Local no evalúa IAM (ver ADR-009).

## Consecuencias

- Cualquier cambio en `src/database.py` que deje de abrir conexión por solicitud
  obliga a repetir el ensayo y actualizar el runbook.
- Si se agrega una migración que **quita** columnas o tablas, el rollback del
  runbook deja de ser suficiente y hay que documentar la restauración desde respaldo.

## Relacionado

`docs/RUNBOOK.md`, ADR-003 (roles), ADR-006 (auditoría y recuperación),
ADR-007 (migración documental y rollback), ADR-009 (seguridad NoSQL), `docs/SECRETS.md`.
