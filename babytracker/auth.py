'Google sign-in, sessions, CSRF guard and the accounts / sharing routes.'

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
import segno
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from babytracker import db
from babytracker.db import LastMemberError, Row, Store

COOKIE          = 'baby_session'
LOGIN_COOKIE    = 'baby_login_state'
INVITE_COOKIE   = 'baby_login_invite'
SESSION_DAYS    = 30
INVITE_HOURS    = 24
LOGIN_MINUTES   = 10
# A real invite token is token_urlsafe(32) (43 characters); anything else is ignored.
INVITE_PATTERN  = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
GOOGLE_AUTH    = 'https://accounts.google.com/o/oauth2/v2/auth'
GOOGLE_TOKEN   = 'https://oauth2.googleapis.com/token'
GOOGLE_CERTS   = 'https://www.googleapis.com/oauth2/v3/certs'
GOOGLE_ISSUERS = ('https://accounts.google.com', 'accounts.google.com')
SAFE_METHODS   = ('GET', 'HEAD', 'OPTIONS')
SECRET_FILE_VAR = 'GOOGLE_CLIENT_SECRET_FILE'

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Settings:
    client_id:     str
    client_secret: str
    public_url:    str

    @property
    def redirect_uri(self) -> str:
        return self.public_url + '/auth/callback'


def read_client_secret(report: bool = False) -> str:
    '''
    The Google client secret, read from the file named by GOOGLE_CLIENT_SECRET_FILE.
    Returns '' when the variable is unset or the file is unreadable. With
    report=True the reason is logged (the path, never the value).
    '''
    path = os.environ.get(SECRET_FILE_VAR, '')
    if not path:
        if report:
            log.error('%s is not set: Google sign-in is unavailable', SECRET_FILE_VAR)
        return ''
    try:
        with open(path, encoding='utf-8') as handle:
            return handle.read().strip()
    except OSError as err:
        if report:
            log.error('%s=%s is unreadable (%s): Google sign-in is unavailable', SECRET_FILE_VAR, path, err.strerror)
        return ''


def settings() -> Settings:
    'Read the environment at call time, so tests can set it per test'
    env = os.environ
    return Settings(
        client_id     = env.get('GOOGLE_CLIENT_ID', ''),
        client_secret = read_client_secret(),
        public_url    = env.get('BABY_PUBLIC_URL', '').rstrip('/'),
    )


@dataclass(frozen=True)
class UserCtx:
    user_id:    int
    baby_id:    int | None
    token_hash: str


@dataclass(frozen=True)
class Ctx:
    user_id:    int
    baby_id:    int
    token_hash: str


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def iso(value: object) -> str | None:
    if not isinstance(value, datetime):
        return None
    return value.isoformat().replace('+00:00', 'Z')


def get_store(request: Request) -> Store:
    store = request.app.state.store
    assert isinstance(store, Store)
    return store


StoreDep = Annotated[Store, Depends(get_store)]


def require_user(request: Request, store: StoreDep) -> UserCtx:
    'The signed-in user; baby_id is None until they belong to a baby'
    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(401, 'unauthenticated')
    token_hash = sha256(token)
    row = store.session(token_hash, db.utcnow())
    if row is None:
        raise HTTPException(401, 'unauthenticated')
    user_id = row['user_id']
    baby_id = row['baby_id']
    assert isinstance(user_id, int)
    if isinstance(baby_id, int) and not store.is_member(user_id, baby_id):
        baby_id = None
    return UserCtx(user_id, baby_id if isinstance(baby_id, int) else None, token_hash)


def require_baby(user: Annotated[UserCtx, Depends(require_user)]) -> Ctx:
    if user.baby_id is None:
        raise HTTPException(409, 'no_baby')
    return Ctx(user.user_id, user.baby_id, user.token_hash)


BabyCtx = Annotated[Ctx, Depends(require_baby)]
UserDep = Annotated[UserCtx, Depends(require_user)]


def csrf_guard(request: Request) -> None:
    '''
    Every write needs an Origin equal to the origin of BABY_PUBLIC_URL, or
    Sec-Fetch-Site: same-origin. Install with
    `FastAPI(..., dependencies=[Depends(csrf_guard)])` so it covers every route.
    '''
    if request.method in SAFE_METHODS:
        return
    origin = request.headers.get('origin')
    if origin is not None:
        split = urlsplit(settings().public_url or str(request.base_url))
        if origin.rstrip('/') != f'{split.scheme}://{split.netloc}':
            raise HTTPException(403, 'bad_origin')
        return
    if request.headers.get('sec-fetch-site') != 'same-origin':
        raise HTTPException(403, 'bad_origin')


# Google: the only two functions that touch the network

def exchange_code(code: str, code_verifier: str, cfg: Settings) -> str:
    'Trade the authorization code for an ID token'
    response = httpx.post(GOOGLE_TOKEN, timeout=10, data={
        'code':          code,
        'client_id':     cfg.client_id,
        'client_secret': cfg.client_secret,
        'redirect_uri':  cfg.redirect_uri,
        'grant_type':    'authorization_code',
        'code_verifier': code_verifier,
    })
    response.raise_for_status()
    token = response.json()['id_token']
    assert isinstance(token, str)
    return token


_jwks = jwt.PyJWKClient(GOOGLE_CERTS)


def verify_id_token(id_token: str, nonce: str, cfg: Settings) -> dict[str, object]:
    'Verify signature, audience, issuer, nonce and email_verified; return the claims'
    key    = _jwks.get_signing_key_from_jwt(id_token)
    claims = jwt.decode(id_token, key.key, algorithms=['RS256'], audience=cfg.client_id, options={'require': ['exp', 'iss', 'aud']})
    if claims.get('iss') not in GOOGLE_ISSUERS:
        raise ValueError('bad issuer')
    if claims.get('nonce') != nonce:
        raise ValueError('bad nonce')
    if claims.get('email_verified') is not True:
        raise ValueError('email not verified')
    return dict(claims)


def start_session(response: Response, store: Store, user_id: int, baby_id: int | None) -> None:
    token = secrets.token_urlsafe(32)
    store.create_session(sha256(token), user_id, baby_id, db.utcnow() + timedelta(days=SESSION_DAYS))
    response.set_cookie(
        COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, secure=True, samesite='lax', path='/',
    )


def login_redirect(path: str, error: str | None = None) -> RedirectResponse:
    return RedirectResponse(path if error is None else f'{path}?error={error}', status_code=302)


auth_router = APIRouter(prefix='/auth')


@auth_router.get('/login')
def login(request: Request, store: StoreDep, invite: str | None = None) -> RedirectResponse:
    cfg      = settings()
    if not cfg.client_secret:
        read_client_secret(report=True)
        raise HTTPException(503, 'google_signin_not_configured')
    # The invite is carried through sign-in in an HttpOnly cookie, never in login_states.
    invite   = invite if invite and INVITE_PATTERN.match(invite) else None
    state    = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    nonce    = secrets.token_urlsafe(16)
    now      = db.utcnow()
    store.save_login_state(sha256(state), verifier, nonce, now + timedelta(minutes=LOGIN_MINUTES))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    query = urlencode({
        'client_id':             cfg.client_id,
        'redirect_uri':          cfg.redirect_uri,
        'response_type':         'code',
        'scope':                 'openid email profile',
        'state':                 state,
        'nonce':                 nonce,
        'code_challenge':        challenge,
        'code_challenge_method': 'S256',
    })
    response = RedirectResponse(f'{GOOGLE_AUTH}?{query}', status_code=302)
    response.set_cookie(LOGIN_COOKIE, state, max_age=LOGIN_MINUTES * 60, httponly=True, secure=True, samesite='lax', path='/auth')
    if invite:
        response.set_cookie(INVITE_COOKIE, invite, max_age=LOGIN_MINUTES * 60, httponly=True, secure=True, samesite='lax', path='/auth')
    return response


@auth_router.get('/callback')
def callback(request: Request, store: StoreDep, code: str | None = None, state: str | None = None) -> RedirectResponse:
    # Every failure below is logged with its reason and no secret, code or token.
    if not code or not state:
        log.warning('sign-in callback without code or state')
        return login_redirect('/', 'login_failed')
    expected = request.cookies.get(LOGIN_COOKIE)
    saved    = store.pop_login_state(sha256(state), db.utcnow())
    # The state is single use and must belong to the browser that started the flow (login CSRF).
    if saved is None or not expected or not hmac.compare_digest(expected.encode(), state.encode()):
        log.warning('sign-in callback with an unknown, expired or foreign state')
        return login_redirect('/', 'login_failed')
    cfg = settings()
    if not cfg.client_secret:
        read_client_secret(report=True)
        return login_redirect('/', 'login_failed')
    try:
        id_token = exchange_code(code, str(saved['code_verifier']), cfg)
        claims   = verify_id_token(id_token, str(saved['nonce']), cfg)
    except httpx.HTTPStatusError as exc:
        # Google's body names the cause (invalid_client, invalid_grant, redirect_uri_mismatch).
        log.warning('sign-in failed: token exchange returned %s: %s', exc.response.status_code, exc.response.text[:200])
        return login_redirect('/', 'login_failed')
    except (httpx.HTTPError, jwt.PyJWTError, ValueError, KeyError) as exc:
        log.warning('sign-in failed: %s: %s', type(exc).__name__, exc)
        return login_redirect('/', 'login_failed')
    email = str(claims.get('email', '')).lower()
    name = claims.get('name')
    user = store.upsert_user(str(claims['sub']), email, str(name) if name else None)
    user_id = user['id']
    assert isinstance(user_id, int)
    if store.is_admin(email):
        store.claim_legacy_baby(user_id)
    babies  = store.memberships(user_id)
    current = babies[0]['baby_id'] if babies else None
    assert current is None or isinstance(current, int)
    invite   = request.cookies.get(INVITE_COOKIE)
    invite   = invite if invite and INVITE_PATTERN.match(invite) else None
    response = login_redirect(f'/join/{invite}' if invite else '/')
    start_session(response, store, user_id, current)
    response.delete_cookie(LOGIN_COOKIE, path='/auth')
    if invite:
        response.delete_cookie(INVITE_COOKIE, path='/auth')
    return response


@auth_router.post('/logout')
def logout(request: Request, store: StoreDep) -> Response:
    token = request.cookies.get(COOKIE)
    if token:
        store.delete_session(sha256(token))
    response = Response(status_code=204)
    response.delete_cookie(COOKIE, path='/', secure=True, httponly=True, samesite='lax')
    return response


accounts_router = APIRouter(prefix='/api')


class BabyIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class SwitchIn(BaseModel):
    baby_id: int


def baby_json(row: Row) -> dict[str, object]:
    return {'id': row['baby_id'] if 'baby_id' in row else row['id'], 'name': row['name']}


@accounts_router.get('/me')
def me(user: UserDep, store: StoreDep) -> dict[str, object]:
    rows = store.query('SELECT id, email, name FROM users WHERE id = ?', [user.user_id])
    if not rows:
        raise HTTPException(401, 'unauthenticated')
    babies  = [baby_json(b) for b in store.memberships(user.user_id)]
    current = next((b for b in babies if b['id'] == user.baby_id), None)
    return {'user': rows[0], 'baby': current, 'babies': babies}


@accounts_router.post('/babies', status_code=201)
def add_baby(body: BabyIn, user: UserDep, store: StoreDep) -> dict[str, object]:
    if store.membership_count(user.user_id) >= db.MAX_BABIES_PER_USER:
        raise HTTPException(429, 'baby_limit_reached')
    baby    = store.create_baby(body.name.strip())
    baby_id = baby['id']
    assert isinstance(baby_id, int)
    store.add_member(user.user_id, baby_id)
    store.set_session_baby(user.token_hash, baby_id)
    return baby_json(baby)


@accounts_router.put('/session/baby')
def switch_baby(body: SwitchIn, user: UserDep, store: StoreDep) -> dict[str, object]:
    if not store.is_member(user.user_id, body.baby_id):
        raise HTTPException(404, 'not_found')
    store.set_session_baby(user.token_hash, body.baby_id)
    return {'baby_id': body.baby_id}


def invite_json(row: Row) -> dict[str, object]:
    return {'id': row['id'], 'expires_at': iso(row['expires_at']), 'created_at': iso(row['created_at'])}


@accounts_router.post('/invites', status_code=201)
def create_invite(ctx: BabyCtx, store: StoreDep) -> dict[str, object]:
    token   = secrets.token_urlsafe(32)
    expires = db.utcnow() + timedelta(hours=INVITE_HOURS)
    row     = store.create_invite(sha256(token), ctx.baby_id, ctx.user_id, expires)
    url     = f'{settings().public_url}/join/{token}'
    svg     = segno.make(url, error='m').svg_inline(scale=6, border=2, omitsize=True)
    return {'id': row['id'], 'url': url, 'expires_at': iso(row['expires_at']), 'qr_svg': svg}


@accounts_router.get('/invites')
def list_invites(ctx: BabyCtx, store: StoreDep) -> list[dict[str, object]]:
    return [invite_json(r) for r in store.open_invites(ctx.baby_id, db.utcnow())]


@accounts_router.delete('/invites/{invite_id}', status_code=204)
def revoke_invite(invite_id: int, ctx: BabyCtx, store: StoreDep) -> Response:
    if not store.revoke_invite(invite_id, ctx.baby_id):
        raise HTTPException(404, 'not_found')
    return Response(status_code=204)


def invite_problem(invite: Row, now: datetime) -> str | None:
    'Why an invite cannot be used, or None when it is usable'
    expires = invite['expires_at']
    if invite.get('revoked_at') is not None:
        return 'invite_revoked'
    if invite.get('used_at') is not None:
        return 'invite_used'
    if not isinstance(expires, datetime) or expires <= now:
        return 'invite_expired'
    return None


def find_invite(store: Store, token: str) -> Row:
    invite = store.invite_by_hash(sha256(token))
    if invite is None:
        raise HTTPException(404, 'not_found')
    return invite


def invite_creator_gone(store: Store, invite: Row) -> bool:
    'An invite is only usable while the member who minted it still belongs to the baby.'
    return not store.is_member(int(str(invite['created_by'])), int(str(invite['baby_id'])))


@accounts_router.get('/invites/{token}/preview')
def preview_invite(token: str, user: UserDep, store: StoreDep) -> dict[str, object]:
    invite  = find_invite(store, token)
    problem = invite_problem(invite, db.utcnow())
    if problem:
        raise HTTPException(410, problem)
    if invite_creator_gone(store, invite):
        raise HTTPException(410, 'invite_revoked')
    return {
        'baby_name':  invite['baby_name'],
        'expires_at': iso(invite['expires_at']),
        'member':     store.is_member(user.user_id, int(str(invite['baby_id']))),
    }


@accounts_router.post('/invites/{token}/accept')
def accept_invite(token: str, user: UserDep, store: StoreDep) -> dict[str, object]:
    invite  = find_invite(store, token)
    baby_id = invite['baby_id']
    assert isinstance(baby_id, int)
    if not store.is_member(user.user_id, baby_id):
        problem = invite_problem(invite, db.utcnow())
        if problem:
            raise HTTPException(410, problem)
        if invite_creator_gone(store, invite):
            raise HTTPException(410, 'invite_revoked')
        if store.redeem_invite(sha256(token), user.user_id, db.utcnow()) is None:
            raise HTTPException(410, 'invite_used')
    store.set_session_baby(user.token_hash, baby_id)
    return {'id': baby_id, 'name': invite['baby_name']}


@accounts_router.get('/members')
def list_members(ctx: BabyCtx, store: StoreDep) -> list[dict[str, object]]:
    return [
        {'user_id': m['user_id'], 'email': m['email'], 'name': m['name'], 'me': m['user_id'] == ctx.user_id}
        for m in store.members(ctx.baby_id)
    ]


def drop_member(store: Store, user_id: int, baby_id: int) -> None:
    try:
        removed = store.remove_member(user_id, baby_id)
    except LastMemberError:
        raise HTTPException(409, 'last_member') from None
    if not removed:
        raise HTTPException(404, 'not_found')


@accounts_router.post('/members/leave', status_code=204)
def leave(ctx: BabyCtx, store: StoreDep) -> Response:
    drop_member(store, ctx.user_id, ctx.baby_id)
    left = store.memberships(ctx.user_id)
    store.set_session_baby(ctx.token_hash, int(str(left[0]['baby_id'])) if left else None)
    return Response(status_code=204)


@accounts_router.delete('/members/{user_id}', status_code=204)
def remove(user_id: int, ctx: BabyCtx, store: StoreDep) -> Response:
    if user_id == ctx.user_id:
        return leave(ctx, store)
    drop_member(store, user_id, ctx.baby_id)
    return Response(status_code=204)
