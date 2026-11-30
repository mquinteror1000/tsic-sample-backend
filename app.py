import os
from flask import Flask, jsonify

app = Flask(__name__)

@app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "tsic-sample-backend"}), 200

@app.get("/api/ping")
def ping():
    return jsonify({
        "message": "Hola desde Flask en Kubernetes",
        "env": os.getenv("APP_ENV", "training")
    }), 200
