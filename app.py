import os
from flask import Flask, jsonify, request
import psycopg

app = Flask(__name__)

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
    return jsonify({
        "id": row[0],
        "texto": row[1],
        "creado_en": row[2].isoformat() if row[2] else None
    }), 201
