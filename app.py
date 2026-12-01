import os
import time
from flask import Flask, Response, jsonify, request
import psycopg
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

app = Flask(__name__)

HTTP_REQUESTS_TOTAL = Counter(
    "cafetsic_http_requests_total",
    "Total de peticiones HTTP procesadas por el backend",
    ["method", "endpoint", "status"],
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "cafetsic_http_request_duration_seconds",
    "Duracion de las peticiones HTTP en segundos",
    ["method", "endpoint"],
)

ORDENES_CREADAS_TOTAL = Counter(
    "cafetsic_ordenes_creadas_total",
    "Total de ordenes de cafeteria creadas",
)

ORDENES_PENDIENTES = Gauge(
    "cafetsic_ordenes_pendientes",
    "Cantidad actual de ordenes en estado pendiente",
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
                CREATE TABLE IF NOT EXISTS ordenes (
                    id SERIAL PRIMARY KEY,
                    cliente TEXT NOT NULL,
                    producto TEXT NOT NULL,
                    estado TEXT NOT NULL DEFAULT 'pendiente',
                    creado_en TIMESTAMP DEFAULT NOW()
                );
            """)
        conn.commit()
    _refresh_pendientes_gauge()


def _refresh_pendientes_gauge():
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM ordenes WHERE estado = 'pendiente';")
                count = cur.fetchone()[0]
        ORDENES_PENDIENTES.set(count)
    except Exception:
        pass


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
        "message": "Cafeteria TSIC operativa en Kubernetes",
        "env": os.getenv("APP_ENV", "training"),
    }), 200


@app.get("/api/items")
def list_items():
    init_db()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, cliente, producto, estado, creado_en FROM ordenes ORDER BY id DESC;"
            )
            rows = cur.fetchall()
    items = [
        {
            "id": r[0],
            "cliente": r[1],
            "producto": r[2],
            "estado": r[3],
            "creado_en": r[4].isoformat() if r[4] else None,
        }
        for r in rows
    ]
    return jsonify(items), 200


@app.post("/api/items")
def create_item():
    data = request.get_json(silent=True) or {}
    cliente = (data.get("cliente") or "Mostrador").strip()
    producto = (data.get("producto") or data.get("texto") or "").strip()
    if not producto:
        return jsonify({"error": "El campo 'producto' es obligatorio"}), 400
    init_db()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO ordenes (cliente, producto, estado)
                VALUES (%s, %s, 'pendiente')
                RETURNING id, cliente, producto, estado, creado_en;
                """,
                (cliente, producto),
            )
            row = cur.fetchone()
        conn.commit()
    ORDENES_CREADAS_TOTAL.inc()
    _refresh_pendientes_gauge()
    return jsonify({
        "id": row[0],
        "cliente": row[1],
        "producto": row[2],
        "estado": row[3],
        "creado_en": row[4].isoformat() if row[4] else None,
    }), 201


@app.patch("/api/items/<int:item_id>/entregar")
def marcar_entregado(item_id: int):
    init_db()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ordenes
                SET estado = 'entregado'
                WHERE id = %s
                RETURNING id, cliente, producto, estado, creado_en;
                """,
                (item_id,),
            )
            row = cur.fetchone()
        conn.commit()
    if not row:
        return jsonify({"error": "Orden no encontrada"}), 404
    _refresh_pendientes_gauge()
    return jsonify({
        "id": row[0],
        "cliente": row[1],
        "producto": row[2],
        "estado": row[3],
        "creado_en": row[4].isoformat() if row[4] else None,
    }), 200


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)
