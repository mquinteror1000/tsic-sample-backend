"""Backend de la cafeteria de demostracion (proyecto-test / sample.cafetsic.com).

API REST sencilla sobre PostgreSQL:
  - productos: menu de la cafeteria
  - pedidos + pedido_items: pedidos de clientes con su flujo de estados
Expone /health para las probes y /metrics para Prometheus.
"""
import os
import time
from decimal import Decimal

import psycopg
from flask import Flask, Response, jsonify, request
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from psycopg.rows import dict_row

app = Flask(__name__)

# --------------------------------------------------------------------------
# Metricas (los nombres se conservan para no romper dashboards existentes)
# --------------------------------------------------------------------------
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
    "Total de pedidos de cafeteria creados",
)
ORDENES_PENDIENTES = Gauge(
    "cafetsic_ordenes_pendientes",
    "Cantidad actual de pedidos activos (pendiente, preparando o listo)",
)

# Flujo de estados de un pedido: estado actual -> estados permitidos
ESTADOS = ("pendiente", "preparando", "listo", "entregado", "cancelado")
ESTADOS_ACTIVOS = ("pendiente", "preparando", "listo")
TRANSICIONES = {
    "pendiente": {"preparando", "cancelado"},
    "preparando": {"listo", "cancelado"},
    "listo": {"entregado"},
    "entregado": set(),
    "cancelado": set(),
}

MENU_INICIAL = [
    ("Espresso", "Café caliente", "35.00", "Shot doble de café de especialidad"),
    ("Americano", "Café caliente", "40.00", "Espresso con agua caliente"),
    ("Capuchino", "Café caliente", "52.00", "Espresso, leche vaporizada y espuma"),
    ("Latte", "Café caliente", "55.00", "Espresso con mucha leche vaporizada"),
    ("Moka", "Café caliente", "60.00", "Latte con chocolate"),
    ("Cold brew", "Bebida fría", "58.00", "Café extraído en frío por 18 horas"),
    ("Frappé de caramelo", "Bebida fría", "68.00", "Café frappé con caramelo"),
    ("Té chai", "Té", "48.00", "Té negro especiado con leche"),
    ("Croissant", "Panadería", "38.00", "Croissant de mantequilla"),
    ("Muffin de arándano", "Panadería", "42.00", "Muffin horneado del día"),
    ("Sándwich de pavo", "Alimentos", "85.00", "Pan artesanal, pavo, queso y vegetales"),
]


def get_conn():
    return psycopg.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", "5432")),
        dbname=os.getenv("DB_NAME", "sampledb"),
        user=os.getenv("DB_USER", "sampleuser"),
        password=os.getenv("DB_PASSWORD", ""),
        row_factory=dict_row,
    )


def init_db():
    """Crea el esquema y precarga el menu. Idempotente y seguro con varios workers."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            # Evita que dos workers de gunicorn inicialicen a la vez
            cur.execute("SELECT pg_advisory_xact_lock(424242);")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS productos (
                    id SERIAL PRIMARY KEY,
                    nombre TEXT NOT NULL UNIQUE,
                    categoria TEXT NOT NULL,
                    precio NUMERIC(10,2) NOT NULL CHECK (precio >= 0),
                    descripcion TEXT NOT NULL DEFAULT '',
                    disponible BOOLEAN NOT NULL DEFAULT TRUE
                );
                CREATE TABLE IF NOT EXISTS pedidos (
                    id SERIAL PRIMARY KEY,
                    cliente TEXT NOT NULL,
                    estado TEXT NOT NULL DEFAULT 'pendiente',
                    total NUMERIC(10,2) NOT NULL DEFAULT 0,
                    notas TEXT NOT NULL DEFAULT '',
                    creado_en TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    actualizado_en TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS pedido_items (
                    id SERIAL PRIMARY KEY,
                    pedido_id INTEGER NOT NULL REFERENCES pedidos(id) ON DELETE CASCADE,
                    producto_id INTEGER NOT NULL REFERENCES productos(id),
                    nombre TEXT NOT NULL,
                    precio_unitario NUMERIC(10,2) NOT NULL,
                    cantidad INTEGER NOT NULL CHECK (cantidad > 0)
                );
            """)
            cur.execute("SELECT COUNT(*) AS n FROM productos;")
            if cur.fetchone()["n"] == 0:
                cur.executemany(
                    "INSERT INTO productos (nombre, categoria, precio, descripcion) VALUES (%s, %s, %s, %s);",
                    MENU_INICIAL,
                )
        conn.commit()
    refresh_pendientes_gauge()


def refresh_pendientes_gauge():
    try:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM pedidos WHERE estado = ANY(%s);", (list(ESTADOS_ACTIVOS),)
            ).fetchone()
        ORDENES_PENDIENTES.set(row["n"])
    except Exception:
        pass


def serializar(row):
    """Convierte Decimal y fechas a tipos JSON."""
    out = {}
    for k, v in row.items():
        if isinstance(v, Decimal):
            out[k] = float(v)
        elif hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


def error(mensaje, status=400):
    return jsonify({"error": mensaje}), status


def obtener_pedido(conn, pedido_id):
    pedido = conn.execute(
        "SELECT id, cliente, estado, total, notas, creado_en, actualizado_en FROM pedidos WHERE id = %s;",
        (pedido_id,),
    ).fetchone()
    if not pedido:
        return None
    items = conn.execute(
        "SELECT producto_id, nombre, precio_unitario, cantidad FROM pedido_items WHERE pedido_id = %s ORDER BY id;",
        (pedido_id,),
    ).fetchall()
    resultado = serializar(pedido)
    resultado["items"] = [serializar(i) for i in items]
    return resultado


_db_lista = False


@app.before_request
def _before_request():
    global _db_lista
    if not _db_lista and request.path.startswith("/api/"):
        try:
            init_db()
            _db_lista = True
        except Exception as exc:
            app.logger.error(f"BD no disponible: {exc}")
            return error("Base de datos no disponible", 503)
    if request.path in ("/metrics", "/health"):
        return None
    request._prom_endpoint = request.url_rule.rule if request.url_rule else "unmatched"
    request._prom_start = time.perf_counter()
    return None


@app.after_request
def _after_request(response):
    start = getattr(request, "_prom_start", None)
    if start is None:
        return response
    endpoint = getattr(request, "_prom_endpoint", "unmatched")
    HTTP_REQUEST_DURATION_SECONDS.labels(method=request.method, endpoint=endpoint).observe(
        max(0.0, time.perf_counter() - start)
    )
    HTTP_REQUESTS_TOTAL.labels(
        method=request.method, endpoint=endpoint, status=str(response.status_code)
    ).inc()
    return response


# --------------------------------------------------------------------------
# Salud y metricas
# --------------------------------------------------------------------------
@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "tsic-sample-backend"}), 200


@app.get("/metrics")
def metrics():
    # Cada worker de gunicorn tiene su propio registro: se recalcula el gauge
    # desde la BD en cada scrape para que no dependa de que worker atendio.
    refresh_pendientes_gauge()
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)


@app.get("/api/ping")
def ping():
    return jsonify({
        "message": "Cafeteria TSIC (demo) operativa en Kubernetes",
        "env": os.getenv("APP_ENV", "training"),
    }), 200


# --------------------------------------------------------------------------
# Productos
# --------------------------------------------------------------------------
@app.get("/api/productos")
def listar_productos():
    solo_disponibles = request.args.get("disponibles") == "1"
    sql = "SELECT id, nombre, categoria, precio, descripcion, disponible FROM productos"
    if solo_disponibles:
        sql += " WHERE disponible"
    sql += " ORDER BY categoria, nombre;"
    with get_conn() as conn:
        rows = conn.execute(sql).fetchall()
    return jsonify([serializar(r) for r in rows]), 200


def _validar_producto(data, parcial=False):
    campos = {}
    if "nombre" in data or not parcial:
        nombre = str(data.get("nombre") or "").strip()
        if not nombre:
            return None, "El campo 'nombre' es obligatorio"
        campos["nombre"] = nombre
    if "categoria" in data or not parcial:
        categoria = str(data.get("categoria") or "").strip()
        if not categoria:
            return None, "El campo 'categoria' es obligatorio"
        campos["categoria"] = categoria
    if "precio" in data or not parcial:
        try:
            precio = Decimal(str(data.get("precio")))
        except Exception:
            return None, "El campo 'precio' debe ser numerico"
        if not precio.is_finite() or precio < 0:
            return None, "El precio debe ser un numero mayor o igual a cero"
        campos["precio"] = precio
    if "descripcion" in data:
        campos["descripcion"] = str(data.get("descripcion") or "").strip()
    if "disponible" in data:
        campos["disponible"] = bool(data.get("disponible"))
    return campos, None


@app.post("/api/productos")
def crear_producto():
    campos, err = _validar_producto(request.get_json(silent=True) or {})
    if err:
        return error(err)
    cols = ", ".join(campos)
    marcas = ", ".join(["%s"] * len(campos))
    try:
        with get_conn() as conn:
            row = conn.execute(
                f"INSERT INTO productos ({cols}) VALUES ({marcas}) "
                "RETURNING id, nombre, categoria, precio, descripcion, disponible;",
                list(campos.values()),
            ).fetchone()
    except psycopg.errors.UniqueViolation:
        return error("Ya existe un producto con ese nombre", 409)
    return jsonify(serializar(row)), 201


@app.patch("/api/productos/<int:producto_id>")
def actualizar_producto(producto_id):
    campos, err = _validar_producto(request.get_json(silent=True) or {}, parcial=True)
    if err:
        return error(err)
    if not campos:
        return error("No hay campos para actualizar")
    asignaciones = ", ".join(f"{c} = %s" for c in campos)
    try:
        with get_conn() as conn:
            row = conn.execute(
                f"UPDATE productos SET {asignaciones} WHERE id = %s "
                "RETURNING id, nombre, categoria, precio, descripcion, disponible;",
                [*campos.values(), producto_id],
            ).fetchone()
    except psycopg.errors.UniqueViolation:
        return error("Ya existe un producto con ese nombre", 409)
    if not row:
        return error("Producto no encontrado", 404)
    return jsonify(serializar(row)), 200


# --------------------------------------------------------------------------
# Pedidos
# --------------------------------------------------------------------------
@app.get("/api/pedidos")
def listar_pedidos():
    estado = request.args.get("estado")
    activos = request.args.get("activos") == "1"
    filtros, params = [], []
    if estado:
        filtros.append("estado = %s")
        params.append(estado)
    if activos:
        filtros.append("estado = ANY(%s)")
        params.append(list(ESTADOS_ACTIVOS))
    where = f" WHERE {' AND '.join(filtros)}" if filtros else ""
    with get_conn() as conn:
        ids = conn.execute(
            f"SELECT id FROM pedidos{where} ORDER BY creado_en DESC LIMIT 100;", params
        ).fetchall()
        pedidos = [obtener_pedido(conn, r["id"]) for r in ids]
    return jsonify(pedidos), 200


@app.get("/api/pedidos/<int:pedido_id>")
def ver_pedido(pedido_id):
    with get_conn() as conn:
        pedido = obtener_pedido(conn, pedido_id)
    if not pedido:
        return error("Pedido no encontrado", 404)
    return jsonify(pedido), 200


@app.post("/api/pedidos")
def crear_pedido():
    data = request.get_json(silent=True) or {}
    cliente = str(data.get("cliente") or "").strip()
    notas = str(data.get("notas") or "").strip()
    items = data.get("items")
    if not cliente:
        return error("El campo 'cliente' es obligatorio")
    if not isinstance(items, list) or not items:
        return error("El pedido debe incluir al menos un producto")

    cantidades = {}
    for item in items:
        try:
            producto_id = int(item["producto_id"])
            cantidad = int(item.get("cantidad", 1))
        except (KeyError, TypeError, ValueError, AttributeError):
            return error("Cada item requiere 'producto_id' y 'cantidad' numericos")
        if cantidad <= 0:
            return error("La cantidad debe ser mayor a cero")
        cantidades[producto_id] = cantidades.get(producto_id, 0) + cantidad

    with get_conn() as conn:
        productos = conn.execute(
            "SELECT id, nombre, precio, disponible FROM productos WHERE id = ANY(%s);",
            (list(cantidades),),
        ).fetchall()
        por_id = {p["id"]: p for p in productos}
        faltantes = [pid for pid in cantidades if pid not in por_id]
        if faltantes:
            return error(f"Productos inexistentes: {faltantes}", 404)
        agotados = [por_id[pid]["nombre"] for pid in cantidades if not por_id[pid]["disponible"]]
        if agotados:
            return error(f"Productos no disponibles: {', '.join(agotados)}", 409)

        total = sum(por_id[pid]["precio"] * cant for pid, cant in cantidades.items())
        pedido_id = conn.execute(
            "INSERT INTO pedidos (cliente, total, notas) VALUES (%s, %s, %s) RETURNING id;",
            (cliente, total, notas),
        ).fetchone()["id"]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO pedido_items (pedido_id, producto_id, nombre, precio_unitario, cantidad) "
                "VALUES (%s, %s, %s, %s, %s);",
                [(pedido_id, pid, por_id[pid]["nombre"], por_id[pid]["precio"], cant)
                 for pid, cant in cantidades.items()],
            )
        conn.commit()
        pedido = obtener_pedido(conn, pedido_id)

    ORDENES_CREADAS_TOTAL.inc()
    refresh_pendientes_gauge()
    return jsonify(pedido), 201


@app.patch("/api/pedidos/<int:pedido_id>/estado")
def cambiar_estado(pedido_id):
    nuevo = str((request.get_json(silent=True) or {}).get("estado") or "").strip()
    if nuevo not in ESTADOS:
        return error(f"Estado invalido. Opciones: {', '.join(ESTADOS)}")
    with get_conn() as conn:
        actual = conn.execute(
            "SELECT estado FROM pedidos WHERE id = %s FOR UPDATE;", (pedido_id,)
        ).fetchone()
        if not actual:
            return error("Pedido no encontrado", 404)
        if nuevo not in TRANSICIONES[actual["estado"]]:
            return error(f"No se puede pasar de '{actual['estado']}' a '{nuevo}'", 409)
        conn.execute(
            "UPDATE pedidos SET estado = %s, actualizado_en = NOW() WHERE id = %s;",
            (nuevo, pedido_id),
        )
        conn.commit()
        pedido = obtener_pedido(conn, pedido_id)
    refresh_pendientes_gauge()
    return jsonify(pedido), 200


@app.get("/api/resumen")
def resumen():
    """Indicadores del dia para el encabezado del frontend."""
    with get_conn() as conn:
        row = conn.execute("""
            SELECT
              COUNT(*) FILTER (WHERE estado = ANY(%s)) AS activos,
              COUNT(*) FILTER (WHERE estado = 'entregado'
                               AND creado_en >= date_trunc('day', NOW())) AS entregados_hoy,
              COALESCE(SUM(total) FILTER (WHERE estado = 'entregado'
                               AND creado_en >= date_trunc('day', NOW())), 0) AS ventas_hoy
            FROM pedidos;
        """, (list(ESTADOS_ACTIVOS),)).fetchone()
    return jsonify(serializar(row)), 200
