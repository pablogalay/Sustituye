"""Login and identity of the current user."""
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session
from ..auth import login
from ..database import get_db
from ..schemas import LoginIn

router=APIRouter()

@router.post('/auth/login')
def authenticate(payload:LoginIn,db:Session=Depends(get_db)): return login(payload.email,payload.password,db)
@router.get('/auth/me')
def current_user(request:Request): return request.state.user
