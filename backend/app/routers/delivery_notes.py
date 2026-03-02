from fastapi import APIRouter, HTTPException
from app.mongodb import get_conn
from app.models.schemas import DeliveryNoteCreate
from typing import List, Optional
import datetime

router = APIRouter(prefix="/delivery-notes", tags=["delivery-notes"])

@router.get("")
def list_delivery_notes():
    """List all delivery notes."""
    try:
        conn = get_conn()
        cur = conn.cursor()
        query = """
            SELECT dn.id, dn.delivery_number, dn.sales_order_id, dn.status, dn.shipped_at, dn.created_at,
                   so.order_number, c.customer_name, so.expected_delivery_date, so.priority_level,
                   (SELECT COUNT(*) FROM delivery_note_items WHERE delivery_note_id = dn.id) as item_count
            FROM delivery_notes dn
            JOIN sales_orders so ON dn.sales_order_id = so.id
            JOIN customers c ON so.customer_id = c.id
            ORDER BY 
                dn.status = 'pending' DESC, -- Pending notes first
                so.expected_delivery_date ASC NULLS LAST, -- Earliest deadline first
                CASE 
                    WHEN so.priority_level = 'urgent' THEN 1 
                    WHEN so.priority_level = 'high' THEN 2 
                    WHEN so.priority_level = 'normal' THEN 3 
                    WHEN so.priority_level = 'low' THEN 4 
                    ELSE 5 
                END,
                dn.id DESC;
        """
        cur.execute(query)
        rows = cur.fetchall()
        cur.close()
        conn.close()
        return rows
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/{note_id}")
def get_delivery_note(note_id: int):
    """Get a delivery note by ID."""
    try:
        conn = get_conn()
        cur = conn.cursor()
        
        # Get Delivery Note Header
        query = """
            SELECT dn.id, dn.delivery_number, dn.sales_order_id, dn.status, dn.shipped_at, dn.created_at,
                   so.order_number, c.customer_name, w.name as warehouse_name
            FROM delivery_notes dn
            JOIN sales_orders so ON dn.sales_order_id = so.id
            JOIN customers c ON so.customer_id = c.id
            JOIN warehouses w ON so.warehouse_id = w.id
            WHERE dn.id = %s
        """
        cur.execute(query, (note_id,))
        note = cur.fetchone()
        
        if not note:
            raise HTTPException(status_code=404, detail="Delivery note not found")
            
        # Get Delivery Note Items
        item_query = """
            SELECT dni.id, dni.shipped_qty, p.name as product_name, p.sku, soi.ordered_qty
            FROM delivery_note_items dni
            JOIN sales_order_items soi ON dni.sales_order_item_id = soi.id
            JOIN products p ON soi.product_id = p.id
            WHERE dni.delivery_note_id = %s
        """
        cur.execute(item_query, (note_id,))
        items = cur.fetchall()
        
        cur.close()
        conn.close()
        
        return {**note, "items": items}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("")
def create_delivery_note(note: DeliveryNoteCreate):
    """Create a delivery note from a sales order."""
    try:
        conn = get_conn()
        cur = conn.cursor()
        
        # Check if sales order exists
        cur.execute("SELECT * FROM sales_orders WHERE id = %s", (note.sales_order_id,))
        so = cur.fetchone()
        if not so:
            raise HTTPException(status_code=404, detail="Sales order not found")
            
        # Check if delivery note already exists for this order
        cur.execute("SELECT id FROM delivery_notes WHERE sales_order_id = %s", (note.sales_order_id,))
        if cur.fetchone():
            raise HTTPException(status_code=400, detail="Delivery note already exists for this order")

        # Generate Delivery Number (DN-YYYYMMDD-XXXX)
        today = datetime.date.today().strftime("%Y%m%d")
        cur.execute("SELECT COUNT(*) FROM delivery_notes WHERE DATE(created_at) = CURRENT_DATE")
        count = cur.fetchone()['count']
        delivery_number = f"DN-{today}-{count + 1:04d}"
        
        # Insert Delivery Note
        cur.execute(
            """
            INSERT INTO delivery_notes (
                delivery_number, sales_order_id, status, shipped_at
            ) VALUES (%s, %s, 'pending', NULL)
            RETURNING id;
            """,
            (delivery_number, note.sales_order_id)
        )
        dn_id = cur.fetchone()['id']
        
        # Get Sales Order Items
        cur.execute("SELECT id, product_id, ordered_qty FROM sales_order_items WHERE sales_order_id = %s", (note.sales_order_id,))
        items = cur.fetchall()
        
        # Insert Delivery Note Items (Assume full shipment for now)
        for item in items:
            cur.execute(
                """
                INSERT INTO delivery_note_items (
                    delivery_note_id, sales_order_item_id, shipped_qty
                ) VALUES (%s, %s, %s)
                """,
                (dn_id, item['id'], item['ordered_qty'])
            )
            
        # Update Sales Order Status to 'processing' (or similar, indicating a DN is created but not shipped)
        cur.execute("UPDATE sales_orders SET status = 'processing' WHERE id = %s", (note.sales_order_id,))
        
        conn.commit()
        cur.close()
        conn.close()
        return {"id": dn_id, "delivery_number": delivery_number, "message": "Delivery note created successfully"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/{note_id}")
def delete_delivery_note(note_id: int):
    """Delete a delivery note."""
    try:
        conn = get_conn()
        cur = conn.cursor()
        
        # Get sales order id to revert status
        cur.execute("SELECT sales_order_id FROM delivery_notes WHERE id = %s", (note_id,))
        res = cur.fetchone()
        if not res:
             raise HTTPException(status_code=404, detail="Delivery note not found")
        sales_order_id = res['sales_order_id']

        # Delete items
        cur.execute("DELETE FROM delivery_note_items WHERE delivery_note_id = %s", (note_id,))
        
        # Delete note
        cur.execute("DELETE FROM delivery_notes WHERE id = %s", (note_id,))
        
        # Revert Sales Order Status (optional, maybe set back to 'pending' or 'ready')
        cur.execute("UPDATE sales_orders SET status = 'ready' WHERE id = %s", (sales_order_id,))
        
        conn.commit()
        cur.close()
        conn.close()
        return {"message": "Delivery note deleted successfully"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
