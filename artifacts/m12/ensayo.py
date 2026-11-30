"""Ensayo M12. Ejecutar sobre un proyecto Compose local y exclusivo cdrl-m12-*."""
import argparse
import hashlib
import json
import math
import subprocess
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener, Request


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def container(project, service):
    ids = docker("ps", "-q", "--filter", f"label=com.docker.compose.project={project}",
                 "--filter", f"label=com.docker.compose.service={service}").splitlines()
    if len(ids) != 1:
        raise ValueError(f"Se esperaba un contenedor activo para {service}")
    return ids[0]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def digest(rows):
    data = json.dumps(sorted(rows, key=lambda row: row["id"]), sort_keys=True,
                      separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def exercise(project, stream, sha):
    require(project.startswith("cdrl-m12-"), "Se requiere un proyecto exclusivo cdrl-m12-*")
    db, app = (container(project, name) for name in ("postgres", "app"))
    port = docker("port", app, "8001/tcp")
    require(port.startswith("127.0.0.1:") and port.count(":") == 1,
            "La API de ensayo debe estar publicada solo en 127.0.0.1")
    base = "http://" + port
    app_started = docker("inspect", "-f", "{{.State.StartedAt}}", app)
    origin = time.perf_counter()

    def log(kind, **data):
        stream.write(json.dumps(dict(tipo=kind, **data), ensure_ascii=False) + "\n")
        stream.flush()

    def request(phase, path, payload=None, index=None):
        body = json.dumps(payload).encode() if payload else None
        call = Request(base + path, data=body, headers={"Content-Type": "application/json"})
        client = build_opener(ProxyHandler({}))
        started = time.perf_counter()
        stamp = utc()
        try:
            response = client.open(call, timeout=12)
        except HTTPError as error:
            response = error
        with response:
            result = json.load(response)
            status = response.status
        return dict(fase=phase, n=index, utc=stamp, t_s=round(started-origin, 6),
                    ms=round((time.perf_counter()-started)*1000, 3), metodo=call.get_method(), ruta=path, entrada=payload, http=status, respuesta=result)

    def probe(phase, path, payload=None):
        row = request(phase, path, payload)
        log("http", **row)
        return row

    total, workers = 120, 8
    start = datetime.now(timezone.utc) - timedelta(minutes=5)
    def payload(i):
        return dict(equipo_codigo="edge-01", metrica="cpu", unidad="porcentaje",
                    valor=20+i%60, medido_en=(start+timedelta(milliseconds=i)).isoformat())

    query = "/lecturas?" + urlencode(dict(equipo="edge-01", metrica="cpu",
        desde=payload(0)["medido_en"], hasta=payload(total)["medido_en"], limite=total+1))
    read_one = "/lecturas?equipo=sensor-01&metrica=cpu&limite=1"
    log("entorno", utc=utc(), commitSha=sha, proyecto=project, api=app, postgres=db,
        inicio_api=app_started, postgres_version=docker("exec", db, "postgres", "--version"),
        clientes=workers, escrituras=total, consultas=40)
    baseline = probe("inicio", query)
    require(baseline["http"] == 200 and baseline["respuesta"] == [], "Ventana ocupada o API caída")
    jobs = []
    for i in range(total):
        jobs.append(("carga", "/lecturas", payload(i), i))
        if i % 3 == 2:
            jobs.append(("carga", read_one, None, i//3))
    load_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        rows = list(pool.map(lambda job: request(*job), jobs))
    duration = time.perf_counter() - load_start
    for row in sorted(rows, key=lambda row: row["t_s"]):
        log("http", **row)
    writes = [r for r in rows if r["metodo"] == "POST"]
    reads = [r for r in rows if r["metodo"] == "GET"]
    require(all(r["http"] == 201 for r in writes), "Escritura fallida bajo carga")
    require(all(r["http"] == 200 and len(r["respuesta"]) == 1 for r in reads),
            "Consulta fallida bajo carga")
    confirmed = [r["respuesta"] for r in writes]
    require(len({r["id"] for r in confirmed}) == total, "IDs repetidos")
    for req in writes:
        sent, saved = req["entrada"], req["respuesta"]
        require(all(saved[k] == sent[k] for k in ("metrica", "unidad", "valor"))
                and datetime.fromisoformat(saved["medido_en"]) == datetime.fromisoformat(sent["medido_en"]),
                "La lectura confirmada difiere de la enviada")
    latency = sorted(r["ms"] for r in rows)
    log("carga", segundos=round(duration, 6), solicitudes_s=round(len(rows)/duration, 3),
        p50_ms=latency[math.ceil(.5*len(rows))-1], p95_ms=latency[math.ceil(.95*len(rows))-1],
        max_ms=max(latency), http=dict(Counter(r["http"] for r in rows)))
    expected = digest(confirmed)
    before = probe("antes_de_falla", query)
    require(before["http"] == 200 and digest(before["respuesta"]) == expected, "Contenido previo desigual")
    pending = payload(total)
    log("detencion", utc=utc(), accion="docker stop -t 15 <postgres del ensayo>")
    try:
        docker("stop", "-t", "15", db)
        state = docker("inspect", "-f", "{{.State.Status}}", db)
        log("estado_postgres", utc=utc(), estado=state)
        require(state == "exited", "PostgreSQL sigue activo")
        failed_read = probe("falla", query)
        failed_write = probe("falla", "/lecturas", pending)
        for row in (failed_read, failed_write):
            require(row["http"] == 503 and row["respuesta"]["detail"]["codigo"] == "base_no_disponible",
                    "Error de dependencia distinto al esperado")
    finally:
        restart = time.perf_counter()
        log("rearranque", utc=utc(), t_s=round(restart-origin, 6), accion="docker start <mismo postgres>")
        docker("start", db)
    deadline = restart + 60
    while True:
        healthy = probe("recuperacion", query)
        if healthy["http"] == 200:
            break
        require(healthy["http"] == 503 and time.perf_counter() < deadline, "Servicio sin recuperar")
        time.sleep(.25)
    recovered = time.perf_counter()
    after = digest(healthy["respuesta"])
    require(after == expected, "Se perdieron o alteraron lecturas, o se insertó la rechazada")
    replay = probe("reintento", "/lecturas", pending)
    require(replay["http"] == 201, "No se pudo reintentar la escritura")
    duplicate = probe("duplicado", "/lecturas", pending)
    require(duplicate["http"] == 409 and duplicate["respuesta"]["detail"]["codigo"] == "lectura_duplicada",
            "El segundo reintento no se rechazó como duplicado")
    final = probe("final", query)
    require(final["http"] == 200 and digest(final["respuesta"]) == digest(confirmed + [replay["respuesta"]]),
            "El conjunto final difiere del confirmado")
    require(docker("inspect", "-f", "{{.State.StartedAt}}", app) == app_started, "La API se reinició")
    log("resultado", utc=utc(), estado="aprobado", lecturas_antes=len(before["respuesta"]),
        lecturas_recuperadas=len(healthy["respuesta"]), lecturas_finales=len(final["respuesta"]),
        sha256_antes=expected, sha256_despues=after, segundos_desde_orden_start=round(recovered-restart, 3),
        api_sin_reinicio=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("proyecto", help="nombre del proyecto Compose exclusivo")
    parser.add_argument("commit", help="SHA de las fuentes desplegadas")
    parser.add_argument("salida", type=Path, help="nuevo archivo .jsonl")
    args = parser.parse_args()
    with args.salida.open("x", encoding="utf-8", newline="\n") as output:
        exercise(args.proyecto, output, args.commit)
