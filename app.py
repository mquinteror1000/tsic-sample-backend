import os
import time
from flask import Flask, Response, jsonify, request
import psycopg
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

app = Flask(__name__)

HTTP_REQUESTS_TOTAL = Counter(
    "tsic_sample_http_requests_total",
    "Total de peticiones HTTP procesadas por el backend",
    ["method", "endpoint", "status"],
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "tsic_sample_http_request_duration_seconds",
    "Duracion de las peticiones HTTP en segundos",
    ["method", "endpoint"],
)

NOTAS_CREATED_TOTAL = Counter(
    "tsic_sample_notas_created_total",
    "Total de notas creadas en PostgreSQL",
)


def get_conn():
    return psycopg.connect(
        host=os.getenv("DB_HOST", "postgres-headless"),
        port=int(os.getenv("DB_PORT", "5432")),
        dbname=os.getenv("DB_NAME", "sampledb"),
        user=os.getenv("DB_USER", "sampleuser"),
        password=os.getenv("DB_PASSWORD", "sampleuser123"),
    )


def init_db():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS notas (
                    id SERIAL PRIMARY KEY,
                    texto TEXT NOT NULL,
                    creado_en TIMESTAMP DEFAULT NOW()
                );
            """)
        conn.commit()


try:
    init_db()
except Exception as exc:
    app.logger.warning(f"No se pudo inicializar BD al importar: {exc}")


@app.before_request
def _before_request():
    if request.path in ("/metrics", "/health"):
        return
    endpoint_label = request.url_rule.rule if request.url_rule else "unmatched"
    request._prom_endpoint = endpoint_label
    request._prom_start = time.perf_counter()


@app.after_request
def _after_request(response):
    if request.path in ("/metrics", "/health"):
        return response
    endpoint_label = getattr(request, "_prom_endpoint", "unmatched")
    start_time = getattr(request, "_prom_start", None)
    if start_time is not None:
        HTTP_REQUEST_DURATION_SECONDS.labels(
            method=request.method,
            endpoint=endpoint_label,
        ).observe(max(0.0, time.perf_counter() - start_time))
    HTTP_REQUESTS_TOTAL.labels(
        method=request.method,
        endpoint=endpoint_label,
        status=str(response.status_code),
    ).inc()
    return response


@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "tsic-sample-backend"}), 200


@app.get("/api/ping")
def ping():
    return jsonify({
        "message": "Hola desde Flask + PostgreSQL en Kubernetes",
        "env": os.getenv("APP_ENV", "training")
    }), 200


@app.get("/api/items")
def list_items():
    init_db()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, texto, creado_en FROM notas ORDER BY id DESC;")
            rows = cur.fetchall()
    items = [
        {"id": r[0], "texto": r[1], "creado_en": r[2].isoformat() if r[2] else None}
        for r in rows
    ]
    return jsonify(items), 200


@app.post("/api/items")
def create_item():
    data = request.get_json(silent=True) or {}
    texto = (data.get("texto") or "").strip()
    if not texto:
        return jsonify({"error": "El campo 'texto' es obligatorio"}), 400
    init_db()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO notas (texto) VALUES (%s) RETURNING id, texto, creado_en;",
                (texto,),
            )
            row = cur.fetchone()
        conn.commit()
    NOTAS_CREATED_TOTAL.inc()
    return jsonify({
        "id": row[0],
        "texto": row[1],
        "creado_en": row[2].isoformat() if row[2] else None
    }), 201


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)
