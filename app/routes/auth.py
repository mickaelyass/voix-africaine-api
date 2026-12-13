import logging
import time
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from fastapi.security import OAuth2PasswordRequestForm

from app.auth_utils import get_current_active_user, require_admin
from app.middleware import get_client_ip, rate_limiter
from app.models import Token, UserPublic, UserCreate
from app.services.auth_service import (
    register_user,
    authenticate_for_token,
    get_current_user_profile, get_all_user, _get_user_public_info,
    get_user_full_stats,
)

logger = logging.getLogger("voix_africaine.auth")

router = APIRouter(prefix="/auth", tags=["Authentication"])

@router.post("/register", response_model=UserPublic)
async def register(user_data: UserCreate):
    return await register_user(user_data)

@router.post("/token", response_model=Token)
async def login(
    form_data: OAuth2PasswordRequestForm = Depends(),
    request: Request = None,
):
    # ==========================================
    # RATE LIMITING — protection brute-force
    # ==========================================
    ip = get_client_ip(request) if request else "unknown"

    if not rate_limiter.check_auth(ip):
        logger.warning(
            "auth_rate_limited",
            extra={"ip": ip, "username": form_data.username},
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Trop de tentatives de connexion. Réessayez dans une minute.",
        )

    rate_limiter.record_auth(ip)

    # ==========================================
    # AUTHENTIFICATION AVEC TIMING
    # ==========================================
    start = time.perf_counter()
    try:
        result = await authenticate_for_token(form_data.username, form_data.password)
    except HTTPException:
        duration = time.perf_counter() - start
        logger.warning(
            "auth_failed",
            extra={
                "ip": ip,
                "username": form_data.username,
                "duration_ms": round(duration * 1000, 1),
            },
        )
        raise

    duration = time.perf_counter() - start
    logger.info(
        "auth_success",
        extra={
            "ip": ip,
            "username": form_data.username,
            "duration_ms": round(duration * 1000, 1),
        },
    )

    # Reset du compteur après un login réussi
    rate_limiter.reset(ip)

    return result

@router.get("/me", response_model=UserPublic)
async def read_users_me(current_user: dict = Depends(get_current_active_user)):
    return {
        "id": str(current_user["_id"]),
        "email": current_user["email"],
        "full_name": current_user["full_name"],
        "role": current_user.get("role", "user"),
        "created_at": current_user["created_at"]
    }

@router.post("/google-auth")

async def google_auth_route(token: str):
    # Implémentation Google OAuth (à compléter)
     pass


@router.get("/google/login")
async def google_login(request: Request):
    """Redirige l'utilisateur vers l'écran de consentement Google."""
    from app.config import settings

    client_id = settings.GOOGLE_CLIENT_ID
    client_secret = settings.GOOGLE_CLIENT_SECRET

    if not client_id or not client_secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Configuration Google OAuth incomplète : renseignez GOOGLE_CLIENT_ID et GOOGLE_CLIENT_SECRET.",
        )

    # Construire l'URL d'autorisation Google
    redirect_uri = str(request.url_for("google_callback"))
    auth_params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid profile email",
        "access_type": "offline",
        "prompt": "select_account",
    }

    auth_url = "https://accounts.google.com/o/oauth2/auth?" + urllib.parse.urlencode(auth_params)

    return RedirectResponse(url=auth_url)


@router.get("/google/callback")
async def google_callback(request: Request):
    """Callback Google : échange le code d'autorisation contre un token et connecte l'utilisateur."""
    from app.config import settings
    from app.database import db
    from app.auth_utils import create_access_token
    from datetime import timedelta
    import httpx

    client_id = settings.GOOGLE_CLIENT_ID
    client_secret = settings.GOOGLE_CLIENT_SECRET

    if not client_id or not client_secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Configuration Google OAuth incomplète.",
        )

    # Récupérer le code d'autorisation
    code = request.query_params.get("code")

    if not code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Code d'autorisation Google manquant.",
        )

    # Échanger le code contre des tokens
    token_params = {
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": str(request.url_for("google_callback")),
        "grant_type": "authorization_code",
    }

    token_response = await httpx.AsyncClient().post(
        "https://oauth2.googleapis.com/token",
        data=token_params,
    )

    if token_response.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Échec de l'échange du token Google.",
        )

    token_data = token_response.json()
    access_token = token_data.get("access_token")

    # Récupérer les informations de l'utilisateur Google
    userinfo_response = await httpx.AsyncClient().get(
        "https://www.googleapis.com/oauth2/v2/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
    )

    if userinfo_response.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Impossible de récupérer les informations utilisateur Google.",
        )

    user_info = userinfo_response.json()
    email = user_info.get("email")
    full_name = user_info.get("name", "Utilisateur Google")

    if not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Aucune adresse email fournie par Google.",
        )

    # Vérifier si l'utilisateur existe déjà
    user = await db["users"].find_one({"email": email})

    if not user:
        # Créer un nouveau compte utilisateur
        user_dict = {
            "email": email,
            "full_name": full_name,
            "hashed_password": "",  # Pas de mot de passe pour login Google-only
            "disabled": False,
            "role": "user",
            "google_id": user_info.get("id"),
        }
        result = await db["users"].insert_one(user_dict)
        user = await db["users"].find_one({"_id": result.inserted_id})
    else:
        # Mettre à jour les infos Google si nécessaire
        await db["users"].update_one(
            {"_id": user["_id"]},
            {"$set": {"google_id": user_info.get("id"), "full_name": full_name}},
        )

    # Créer un token JWT pour l'utilisateur
    access_token_jwt = create_access_token(
        data={"sub": str(user["_id"])},
        expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
    )

    frontend_url = settings.FRONTEND_URL or "https://voixafricaine.netlify.app"
    return RedirectResponse(
        url=(
            f"{frontend_url}/login"
            f"?token={access_token_jwt}"
            f"&email={urllib.parse.quote(user['email'])}"
            f"&name={urllib.parse.quote(user['full_name'])}"
        )
    )

@router.get("/api",response_model=list[UserPublic])
async def alluser(current_user: dict = Depends(require_admin)):
    return await get_all_user()


@router.get("/stats/{user_id}")
async def get_user_stats(
    user_id: str,
    current_user: dict = Depends(require_admin),
):
    """Statistiques complètes d'un utilisateur (admin uniquement).

    Retourne le profil, les lectures, commentaires et chapitres créés.
    Placé avant `/{user_id}` pour éviter toute ambiguïté de routage.
    """
    return await get_user_full_stats(user_id)


@router.get("/{user_id}", response_model=UserPublic)
async def get_user(
    user_id: str,
    current_user: dict = Depends(get_current_active_user),
):
    # Données personnelles : seul l'utilisateur lui-même ou un
    # administrateur peut consulter un profil (cf. readme §5 point 7).
    if (
        current_user.get("role", "user") != "admin"
        and str(current_user["_id"]) != user_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Accès refusé",
        )
    return await _get_user_public_info(user_id)