from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.db import get_db
from app.schemas import ProductDetailOut, ProductOut
from app.services import reading_sales as sales

router = APIRouter(prefix="/products", tags=["products"])


@router.get("", response_model=list[ProductDetailOut])
def get_products(db: Session = Depends(get_db)) -> list[ProductDetailOut]:
    return [p for code in sales.SELLABLE_CODES if (p := sales.listed_product(db, code))] if sales.channels() else []


@router.get("/default", response_model=ProductOut)
def get_default_product(db: Session = Depends(get_db)) -> ProductOut:
    prod = sales.listed_product(db) if sales.channels() else None
    if not prod:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not available",
        )
    return prod


@router.get("/{code}", response_model=ProductDetailOut)
def get_product_by_code(code: str, db: Session = Depends(get_db)) -> ProductDetailOut:
    sales.require_on_sale(code)
    prod = sales.listed_product(db, code) if sales.channels() else None
    if not prod or prod.code != code:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found",
        )
    return prod
