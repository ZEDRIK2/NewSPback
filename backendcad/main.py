from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Depends, BackgroundTasks, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import text
from typing import List, Optional
import json
from datetime import date
from pydantic import BaseModel
from database import get_db
from models import ProductBatch
from fastapi.middleware.cors import CORSMiddleware
from twilio.rest import Client  # <-- Importación de Twilio

app = FastAPI(title="NewSP API")

# --- CONFIGURACIÓN CORS ---
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:4200"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- SCHEMAS ---
class ProductCreate(BaseModel):
    name: str
    category: str
    batch: str
    sku: str
    stock: int
    unit: str
    mfgDate: Optional[date] = None
    expDate: date
    supplier: str
    refNo: Optional[str] = None

# --- WEBSOCKET MANAGER ---
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []
    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)
    def disconnect(self, websocket: WebSocket):
        self.active_connections.remove(websocket)
    async def broadcast(self, message: str):
        for connection in self.active_connections:
            await connection.send_text(message)

manager = ConnectionManager()

# --- RUTAS REST API ---
@app.get("/api/inventory/products")
def get_all_products(db: Session = Depends(get_db)):
    query = text("""
        SELECT c.name, c.sku, c.category, b.expiry_date as expiry, b.current_stock as stock, b.status, b.batch_number as batch
        FROM product_batches b JOIN product_catalog c ON b.catalog_id = c.id
    """)
    result = db.execute(query).fetchall()
    
    products = []
    hoy = date.today()
    for row in result:
        fecha_caducidad = row[3]
        dias_restantes = (fecha_caducidad - hoy).days if fecha_caducidad else 0
        products.append({
            "name": row[0], "sku": row[1], "category": row[2], "expiry": str(fecha_caducidad),
            "stock": row[4], "status": row[5].upper(), "batch": row[6], "daysLeft": dias_restantes
        })
    return products

@app.post("/api/inventory/products")
def create_product(product: ProductCreate, db: Session = Depends(get_db)):
    try:
        tenant_res = db.execute(text("SELECT id FROM tenants LIMIT 1")).fetchone()
        branch_res = db.execute(text("SELECT id FROM branches LIMIT 1")).fetchone()
        if not tenant_res or not branch_res:
            raise Exception("No existen empresas o sucursales registradas.")
            
        tenant_id, branch_id = tenant_res[0], branch_res[0]
        
        check_catalog = text("SELECT id FROM product_catalog WHERE sku = :sku")
        result = db.execute(check_catalog, {"sku": product.sku}).fetchone()
        
        if result:
            catalog_id = result[0]
        else:
            insert_catalog = text("INSERT INTO product_catalog (tenant_id, sku, name, category, unit) VALUES (:tenant_id, :sku, :name, :category, :unit) RETURNING id")
            catalog_id = db.execute(insert_catalog, {"tenant_id": tenant_id, "sku": product.sku, "name": product.name, "category": product.category, "unit": product.unit.lower()}).fetchone()[0]

        insert_batch = text("INSERT INTO product_batches (tenant_id, branch_id, catalog_id, batch_number, po_reference, manufacture_date, expiry_date, initial_stock, current_stock, status) VALUES (:tenant_id, :branch_id, :catalog_id, :batch, :refNo, :mfgDate, :expDate, :stock, :stock, 'ok')")
        db.execute(insert_batch, {"tenant_id": tenant_id, "branch_id": branch_id, "catalog_id": catalog_id, "batch": product.batch, "refNo": product.refNo, "mfgDate": product.mfgDate, "expDate": product.expDate, "stock": product.stock})
        db.commit() 
        return {"message": "Producto guardado con éxito"}
    except Exception as e:
        db.rollback() 
        raise HTTPException(status_code=400, detail=str(e))

# --- TAREAS EN SEGUNDO PLANO (WHATSAPP CON TWILIO) ---
def send_whatsapp_alert(phone_number: str, product_name: str, days_left: int):
    account_sid = 'ACa11437f1e27888c345ed235998ee5c5c'
    auth_token = 'd0b53910e54ef124357c7b7f2e3bcfe7'
    client = Client(account_sid, auth_token)

    try:
        # Usamos la plantilla oficial de Twilio en lugar de un 'body' libre
        message = client.messages.create(
            from_='whatsapp:+14155238886',
            to=f'whatsapp:{phone_number}',
            content_sid='HXB5b62575e6e4ff6129ad7c8efe1f983e', # <--- Tu ID de plantilla
            # Esto llena los huecos de la plantilla (1 y 2 según tu panel de Twilio)
            content_variables=json.dumps({
                "1": product_name,
                "2": str(days_left)
            })
        )
        print(f"✅ Twilio aceptó la plantilla. SID: {message.sid}")
    except Exception as e:
        print(f"❌ ERROR DE TWILIO: {e}")

@app.post("/api/inventory/trigger-alerts")
async def trigger_alerts(background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    
    query = text("SELECT c.name, b.expiry_date FROM product_batches b JOIN product_catalog c ON b.catalog_id = c.id")
    batches = db.execute(query).fetchall()
    
    hoy = date.today()
    alertas_enviadas = 0
    
    for row in batches:
        product_name, expiry_date = row[0], row[1]
        dias_restantes = (expiry_date - hoy).days
        
        if 0 <= dias_restantes <= 7:
            
            phone = "+5216682041599" 
            background_tasks.add_task(send_whatsapp_alert, phone, product_name, dias_restantes)
            alertas_enviadas += 1
    
    return {"message": f"Se procesaron {alertas_enviadas} alertas de WhatsApp en segundo plano."}

# --- ENDPOINT WEBSOCKET ---
@app.websocket("/ws/dashboard")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)