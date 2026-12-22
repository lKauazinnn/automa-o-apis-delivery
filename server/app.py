"""API local que serve de ponte entre a interface React e a Merchant/Catalog API do iFood.
Existe pra manter o clientSecret longe do navegador, validar os dados antes de gravar de
verdade, tentar de novo automaticamente quando o iFood devolve rate limit/erro transiente,
e registrar em log/auditoria tudo que é alterado no catálogo real."""
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import string
import sys
import time
from functools import wraps
from logging.handlers import RotatingFileHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
# Módulos irmãos (desempenho.py, alertas.py) — vale também quando o worker importa `server.app`.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

import requests  # noqa: E402
import uuid  # noqa: E402
from datetime import date, datetime, timedelta, timezone  # noqa: E402

from flask import Flask, g, jsonify, request  # noqa: E402
from flask_cors import CORS  # noqa: E402
from werkzeug.exceptions import HTTPException  # noqa: E402

from ifood_automacao.pedidos import (  # noqa: E402
    CODIGO_EVENTO_LABEL,
    TIPO_IFOOD_PARA_INTERNO,
    accept_dispute,
    acknowledge_events,
    cancel_order,
    confirm_order,
    dispatch_order,
    get_cancellation_reasons,
    get_order_details,
    poll_events,
    ready_to_pickup,
    reject_dispute,
)
from ifood_automacao.financeiro import get_financial_events, get_sales, get_settlements  # noqa: E402
from ifood_automacao import analytics as ifood_analytics  # noqa: E402
from ifood_automacao import avaliacoes as ifood_avaliacoes  # noqa: E402
import desempenho  # noqa: E402  (server/desempenho.py — agregações da tela Desempenho)
import alertas  # noqa: E402  (server/alertas.py — aviso no WhatsApp quando a loja fecha)
from ifood_automacao.client import (  # noqa: E402
    create_category,
    create_combo,
    create_interruption,
    create_option,
    create_option_group,
    delete_category,
    delete_interruption,
    delete_item,
    delete_option,
    delete_option_group,
    edit_category,
    edit_option,
    get_category,
    get_merchant_details,
    get_merchant_status,
    get_opening_hours,
    list_catalogs,
    list_categories,
    list_merchants,
    list_interruptions,
    list_option_groups,
    patch_item_external_code,
    set_opening_hours,
    update_item_price,
    update_item_shifts,
    update_item_status,
    update_option_price,
    update_option_status,
    upload_image,
    upsert_item,
)
from ifood_automacao.rate_limit import com_retry  # noqa: E402

# No Vercel o filesystem da função é efêmero (nada escrito em disco sobrevive entre
# invocações), então lá logamos só em stdout — o próprio Vercel já mostra isso no
# dashboard da função. Local, mantém o arquivo em data/app.log pra inspeção offline.
RODANDO_NO_VERCEL = bool(os.environ.get("VERCEL"))
handlers = [logging.StreamHandler()]
if not RODANDO_NO_VERCEL:
    DATA_DIR = Path(__file__).resolve().parent.parent / "data"
    DATA_DIR.mkdir(exist_ok=True)
    LOG_PATH = DATA_DIR / "app.log"
    handlers.append(RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=handlers,
)
logger = logging.getLogger("ifood_app")

app = Flask(__name__)
# VIEWER_ORIGIN aceita uma ou mais origens separadas por vírgula (ex: localhost + IP da
# rede local), pra dar pra acessar o painel de outro dispositivo na mesma rede.
VIEWER_ORIGINS = [
    origem.strip() for origem in os.environ.get("VIEWER_ORIGIN", "http://localhost:5173").split(",") if origem.strip()
]
CORS(app, origins=VIEWER_ORIGINS)

MERCHANT_ID_PADRAO = os.environ["IFOOD_MERCHANT_ID"]
PAUSA_ENTRE_CHAMADAS = 0.15  # segundos, para não estourar rate limit em operações em massa

CAMPOS_OBRIGATORIOS = ["nome", "categoria", "codigo_pdv", "preco"]
PAPEIS_QUE_PODEM_CRIAR_ITEM = ("administrador", "gerente")
PAPEIS_VALIDOS = {"administrador", "gerente", "operador"}

# Auditoria e login ficam no Supabase (tabelas criadas por sql/001_* e sql/002_*), via REST
# direto com `requests` — sem depender do pacote supabase-py. Se não estiver configurado,
# a auditoria vira no-op (loga um aviso) e o login fica indisponível, em vez de derrubar o
# resto da API.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")
SUPABASE_CONFIGURADO = bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)


def _supabase_headers():
    return {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type": "application/json",
    }


class ErroAutenticacao(Exception):
    """Falha de login/permissão — sessão ausente/expirada (401) ou papel sem acesso (403)."""

    def __init__(self, mensagem, status=401):
        super().__init__(mensagem)
        self.status = status


class ErroPedidoRecusado(Exception):
    """O iFood recusou a mudanca de status deste pedido. Vira 409 com o motivo real, em vez
    do 4xx generico de "servico remoto" — o KDS precisa dizer POR QUE desfez o movimento."""

    def __init__(self, mensagem, detalhe=""):
        super().__init__(mensagem)
        self.detalhe = detalhe


def usuario_atual():
    """Valida a sessão (header Authorization: Bearer <token>, emitido pelo Supabase Auth no
    login do front) direto com o Supabase, e busca o papel real na tabela `perfis`. Não confia
    em nada que o cliente autodeclara: token inválido/expirado vira 401, usuário sem perfil
    cadastrado vira 403."""
    if not SUPABASE_CONFIGURADO:
        raise ErroAutenticacao("Login indisponível: Supabase não configurado no servidor.", 500)

    auth_header = request.headers.get("Authorization", "")
    token = auth_header[len("Bearer ") :].strip() if auth_header.startswith("Bearer ") else ""
    if not token:
        raise ErroAutenticacao("Faça login para continuar.", 401)

    try:
        resp = requests.get(
            f"{SUPABASE_URL}/auth/v1/user",
            headers={"apikey": SUPABASE_ANON_KEY or SUPABASE_SERVICE_ROLE_KEY, "Authorization": f"Bearer {token}"},
            timeout=10,
        )
    except requests.exceptions.RequestException as exc:
        raise ErroAutenticacao(f"Não consegui validar o login com o Supabase: {exc}", 502) from exc
    if resp.status_code != 200:
        raise ErroAutenticacao("Sessão inválida ou expirada. Faça login de novo.", 401)
    usuario_auth = resp.json()

    try:
        # Os acessos (papel por loja, sql/012) vêm na mesma consulta do perfil.
        resp_perfil = requests.get(
            f"{SUPABASE_URL}/rest/v1/perfis",
            headers=_supabase_headers(),
            params={
                "select": "id,email,nome,senha_temporaria,super_admin,acessos(papel,lojas(merchant_id))",
                "id": f"eq.{usuario_auth.get('id')}",
            },
            timeout=10,
        )
        resp_perfil.raise_for_status()
        perfis = resp_perfil.json()
    except requests.exceptions.RequestException as exc:
        raise ErroAutenticacao(f"Não consegui buscar o perfil do usuário: {exc}", 502) from exc

    if not perfis:
        raise ErroAutenticacao("Login válido, mas sem perfil cadastrado. Fale com um administrador.", 403)
    perfil = perfis[0]
    perfil["super_admin"] = bool(perfil.get("super_admin"))
    perfil["acessos"] = {
        a["lojas"]["merchant_id"]: a["papel"] for a in perfil.get("acessos") or [] if a.get("lojas")
    }
    return perfil


# Multi-cliente (sql/012): o papel é POR LOJA (tabela `acessos`). Super admin é administrador em
# todas. `g.usuario["papel"]` vira o papel na loja da requisição (?loja= ou "loja" no corpo); sem
# loja, o maior papel que a pessoa tem em alguma loja — rotas que somam várias lojas filtram com
# _lojas_do_usuario().
ORDEM_PAPEIS = {"operador": 1, "gerente": 2, "administrador": 3}


def _papel_na_loja(usuario, merchant_id):
    if usuario.get("super_admin"):
        return "administrador"
    return usuario.get("acessos", {}).get(str(merchant_id))


def _loja_da_requisicao():
    loja = request.args.get("loja")
    if not loja and request.is_json:
        loja = (request.get_json(silent=True) or {}).get("loja")
    return str(loja).strip() if loja else None


def _exigir_loja(merchant_id):
    """403 se o usuário logado não tem acesso a essa loja."""
    if not _papel_na_loja(g.usuario, merchant_id):
        raise ErroAutenticacao("Você não tem acesso a esta loja.", 403)


def _carregar_usuario():
    usuario = usuario_atual()
    loja = _loja_da_requisicao()
    if loja:
        papel = _papel_na_loja(usuario, loja)
        if not papel:
            raise ErroAutenticacao("Você não tem acesso a esta loja.", 403)
    elif usuario["super_admin"]:
        papel = "administrador"
    else:
        papel = max(usuario["acessos"].values(), key=ORDEM_PAPEIS.get, default=None)
    usuario["papel"] = papel
    g.usuario = usuario


def requer_login(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        _carregar_usuario()
        return func(*args, **kwargs)

    return wrapper


def requer_papel(*papeis_permitidos):
    def decorador(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            _carregar_usuario()
            if g.usuario["papel"] not in papeis_permitidos:
                raise ErroAutenticacao("Você não tem permissão pra fazer isso.", 403)
            return func(*args, **kwargs)

        return wrapper

    return decorador


def requer_super_admin(func):
    """Criar/remover loja, usuários e marca: só o dono da plataforma."""

    @wraps(func)
    def wrapper(*args, **kwargs):
        _carregar_usuario()
        if not g.usuario["super_admin"]:
            raise ErroAutenticacao("Só o administrador da plataforma pode fazer isso.", 403)
        return func(*args, **kwargs)

    return wrapper


def _merchant_id() -> str:
    """Loja alvo da requisição: vem de ?loja=<id> na query string (já validada contra os acessos
    pelo requer_login/requer_papel). Sem loja, só o super admin cai na padrão do .env."""
    loja = _loja_da_requisicao()
    if loja:
        return loja
    if g.get("usuario", {}).get("super_admin"):
        return MERCHANT_ID_PADRAO
    raise ValueError("Escolha uma loja (?loja=<merchant_id>).")


def _filtro_in(valores):
    """Filtro `in.(...)` do PostgREST com cada valor entre aspas. Lista vazia não casa com nada."""
    return "in.(" + (",".join(f'"{v}"' for v in valores) or '""') + ")"


def _catalog_id(merchant_id):
    catalogos = com_retry(list_catalogs, merchant_id)
    if not catalogos:
        raise ValueError(f"A loja {merchant_id} não tem nenhum catálogo configurado no iFood.")
    return catalogos[0]["catalogId"]


def _categoria_id(nome_categoria, categorias_existentes, merchant_id, catalog_id):
    for cat in categorias_existentes:
        if cat["name"].strip().lower() == nome_categoria.strip().lower():
            return cat["id"]
    nova = com_retry(create_category, merchant_id, catalog_id, name=nome_categoria.strip())
    return nova.get("categoryId") or nova["id"]


def registrar_auditoria(operador, acao, item_id="", codigo_pdv="", nome="", detalhe="", valor_de="", valor_para="", merchant_id=None):
    """Grava uma linha na tabela `auditoria` do Supabase para toda ação que altera o catálogo
    real. É best-effort: se o Supabase estiver fora do ar ou mal configurado, só loga o erro
    e segue — auditoria não pode derrubar a ação de verdade (pausar/criar/etc) que já aconteceu
    no iFood. `valor_de`/`valor_para` alimentam o "antes → depois" da tela de Auditoria (só
    preenchido em alterar_preco/alterar_codigo_pdv, onde o front já sabe o valor anterior)."""
    operador = operador or "desconhecido"
    logger.info("auditoria: operador=%s acao=%s item_id=%s %s", operador, acao, item_id, detalhe)

    if not SUPABASE_CONFIGURADO:
        logger.warning("SUPABASE_URL/SUPABASE_SERVICE_ROLE_KEY não configurados — auditoria não gravada.")
        return

    # Loja atual, pra a auditoria poder ser filtrada por loja no dashboard (best-effort).
    # `merchant_id` explícito existe pro worker, que roda fora de uma requisição.
    try:
        loja_atual = merchant_id or request.args.get("loja") or MERCHANT_ID_PADRAO
    except Exception:
        loja_atual = MERCHANT_ID_PADRAO

    try:
        resp = requests.post(
            f"{SUPABASE_URL}/rest/v1/auditoria",
            headers=_supabase_headers(),
            json={
                "operador": operador,
                "acao": acao,
                "item_id": item_id,
                "codigo_pdv": codigo_pdv,
                "nome": nome,
                "detalhe": detalhe,
                "valor_de": valor_de,
                "valor_para": valor_para,
                "merchant_id": loja_atual,
            },
            timeout=10,
        )
        resp.raise_for_status()
    except requests.exceptions.RequestException as exc:
        logger.error("Falha ao gravar auditoria no Supabase: %s", exc)


@app.errorhandler(Exception)
def tratar_erro(exc):
    """Converte qualquer falha (login, rede, API do iFood/Supabase, validação) numa resposta
    JSON legível, em vez de deixar subir um 500 cru com stack trace pro navegador."""
    if isinstance(exc, HTTPException):
        return exc

    if isinstance(exc, ErroAutenticacao):
        logger.warning("Falha de autenticação/permissão (%s): %s", exc.status, exc)
        return jsonify({"erro": str(exc)}), exc.status

    if isinstance(exc, ErroPedidoRecusado):
        logger.warning("Pedido recusado pelo iFood: %s", exc)
        return jsonify({"erro": str(exc), "detalhe": exc.detalhe}), 409

    if isinstance(exc, requests.exceptions.HTTPError):
        status = exc.response.status_code if exc.response is not None else 502
        detalhe = exc.response.text if exc.response is not None else str(exc)
        logger.error("Erro numa API remota (%s): %s", status, detalhe)
        status_resposta = status if 400 <= status < 500 else 502
        return jsonify({"erro": "A operação foi recusada pelo serviço remoto (iFood ou Supabase).", "detalhe": detalhe}), status_resposta

    if isinstance(exc, requests.exceptions.RequestException):
        logger.error("Falha de rede ao falar com uma API remota: %s", exc)
        return jsonify({"erro": "Não consegui falar com o iFood/Supabase (rede ou timeout)."}), 502

    if isinstance(exc, ValueError):
        logger.warning("Requisição inválida: %s", exc)
        return jsonify({"erro": str(exc)}), 400

    logger.exception("Erro inesperado")
    detalhe_log = "os logs da função no dashboard do Vercel" if RODANDO_NO_VERCEL else "data/app.log"
    return jsonify({"erro": f"Erro interno inesperado. Veja {detalhe_log} para detalhes."}), 500


@app.get("/api/saude")
def saude():
    return jsonify({"status": "ok"})


# --------------------------------------------------------------------------- Marca (white-label)
# Nome, cor e logo da empresa cliente. GET é público porque a tela de login já mostra a marca,
# antes de existir sessão. Fallback: MARCA_NOME/MARCA_COR do .env, depois o padrão do produto.

MARCA_PADRAO = {
    "nome": os.environ.get("MARCA_NOME") or "PausaFast",
    "cor": os.environ.get("MARCA_COR") or "#2B59C3",
    "logo": None,
}
LOGO_MAX_BYTES = 300_000
TIPOS_LOGO = ("data:image/png;", "data:image/svg+xml;", "data:image/jpeg;", "data:image/webp;")


def _cliente_da_loja(merchant_id):
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/lojas",
        headers=_supabase_headers(),
        params={"select": "cliente_id", "merchant_id": f"eq.{merchant_id}"},
        timeout=10,
    )
    resp.raise_for_status()
    linhas = resp.json()
    if not linhas or not linhas[0].get("cliente_id"):
        raise ValueError("Loja não cadastrada (ou sem cliente).")
    return linhas[0]["cliente_id"]


@app.get("/api/marca")
def get_marca():
    """Marca do cliente: ?cliente=<slug> (tela de login, link por cliente) ou ?loja=<merchant_id>
    (painel, loja ativa). Sem nenhum dos dois, a marca padrão — nunca a de um cliente qualquer."""
    slug = (request.args.get("cliente") or "").strip().lower()
    loja = (request.args.get("loja") or "").strip()
    if not SUPABASE_CONFIGURADO or not (slug or loja):
        return jsonify(MARCA_PADRAO)
    try:
        if slug:
            params = {"select": "slug,marca_nome,marca_cor,marca_logo", "slug": f"eq.{slug}"}
        else:
            params = {"select": "slug,marca_nome,marca_cor,marca_logo", "id": f"eq.{_cliente_da_loja(loja)}"}
        resp = requests.get(f"{SUPABASE_URL}/rest/v1/clientes", headers=_supabase_headers(), params=params, timeout=10)
        resp.raise_for_status()
        linhas = resp.json()
    except (requests.exceptions.RequestException, ValueError) as exc:
        logger.warning("Não consegui ler a marca (rodou a migration 012?): %s", exc)
        return jsonify(MARCA_PADRAO)
    if not linhas:
        return jsonify(MARCA_PADRAO)
    c = linhas[0]
    marca = {"nome": c.get("marca_nome"), "cor": c.get("marca_cor"), "logo": c.get("marca_logo")}
    return jsonify({**MARCA_PADRAO, **{k: v for k, v in marca.items() if v}, "cliente": c["slug"]})


@app.put("/api/marca")
@requer_super_admin
def definir_marca():
    dados = request.get_json(silent=True) or {}
    nome = str(dados.get("nome", "")).strip()
    cor = str(dados.get("cor", "")).strip()
    logo = dados.get("logo") or None
    if not nome or len(nome) > 40:
        raise ValueError("O nome da marca é obrigatório (até 40 caracteres).")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", cor):
        raise ValueError("A cor deve ser um hex no formato #RRGGBB.")
    if logo is not None:
        logo = str(logo)
        if not logo.startswith(TIPOS_LOGO):
            raise ValueError("A logo deve ser PNG, SVG, JPEG ou WEBP.")
        if len(logo) > LOGO_MAX_BYTES:
            raise ValueError("A logo passou de 300 KB. Exporte numa resolução menor.")

    # A marca é do cliente dono da loja ativa.
    resp = requests.patch(
        f"{SUPABASE_URL}/rest/v1/clientes",
        headers={**_supabase_headers(), "Prefer": "return=representation"},
        params={"id": f"eq.{_cliente_da_loja(_merchant_id())}"},
        json={"marca_nome": nome, "marca_cor": cor.upper(), "marca_logo": logo},
        timeout=10,
    )
    resp.raise_for_status()
    registrar_auditoria(g.usuario["nome"], "definir_marca", nome=nome, detalhe=f"cor {cor.upper()}" + (" · com logo" if logo else ""))
    return jsonify({"nome": nome, "cor": cor.upper(), "logo": logo, "cliente": resp.json()[0]["slug"]})


@app.get("/api/eu")
@requer_login
def eu():
    """Devolve quem é o usuário logado (id, email, nome, papel, super_admin, acessos) — o front
    usa isso depois do login pra saber o nome/papel de verdade, sem falar direto com a tabela
    perfis. `papel` aqui é o maior papel que a pessoa tem; o papel em cada loja vem em /api/lojas."""
    return jsonify(g.usuario)


@app.get("/api/lojas")
@requer_login
def get_lojas():
    """Lojas a que o usuário tem acesso (`acessos`; super admin vê todas), cada uma com o papel
    dele nela e o cliente dono. Ordenadas por cliente, pro seletor agrupar."""
    lojas = [{**loja, "plataforma": loja.get("plataforma") or "ifood"} for loja in _lojas_do_usuario()]
    lojas.sort(key=lambda l: ((l.get("cliente") or {}).get("nome") or "").lower())
    return jsonify(lojas)


@app.get("/api/lojas-verificacao-ifood")
@requer_login
def verificar_lojas_ifood():
    """Cruza o painel com o GET /merchants do iFood: devolve os merchant_ids que o iFood
    reconhece como vinculados às credenciais atuais. Serve só pra exibir o selo "verificada no
    iFood" — NÃO bloqueia a listagem: se a API do iFood cair/negar, volta disponivel=False e o
    front simplesmente não mostra o selo."""
    try:
        merchants = com_retry(list_merchants)
        ids = {
            str(m.get("id") or m.get("merchantId") or m.get("uuid") or "").strip()
            for m in (merchants or [])
            if isinstance(m, dict)
        }
        # O app é um só pra todos os clientes: nunca devolve merchant de quem o usuário não acessa.
        return jsonify({"disponivel": True, "merchant_ids": sorted(i for i in ids if i and _papel_na_loja(g.usuario, i))})
    except Exception as exc:
        logger.warning("Não consegui verificar lojas no iFood (GET /merchants): %s", exc)
        return jsonify({"disponivel": False, "merchant_ids": []})


@app.get("/api/lojas-verificacao-99")
@requer_login
def verificar_lojas_99():
    """Sessão (autorização) de cada loja 99Food cadastrada: se o 99 entrega o token da loja pro
    app de produção, a sessão está ativa. Devolve {merchant_id: {ativa, validade, erro, status}}
    pro selo da tela Lojas. Uma loja com problema nunca derruba as outras."""
    if not (food99 and FOOD99_CONFIGURADO):
        return jsonify({"disponivel": False, "lojas": {}})
    from food99_automacao import auth as auth99

    resultado = {}
    for loja in _lojas_do_usuario():
        if (loja.get("plataforma") or "ifood") != "99food":
            continue
        mid = str(loja["merchant_id"])
        try:
            auth99.get_auth_token(mid)
            exp = auth99._cache.get(mid, (None, 0))[1]
            # Aberta/fechada NÃO vem daqui: a tela usa /api/lojas/status (mesma verificação da
            # tela Status, com o que o monitor já gravou), pra não dobrar chamadas ao 99.
            info = {"ativa": True, "validade": datetime.fromtimestamp(exp, timezone.utc).isoformat() if exp else None, "erro": None}
        except Exception as exc:  # noqa: BLE001
            texto = str(exc)
            info = {
                "ativa": False,
                "validade": None,
                "status": None,
                "erro": "Loja sem autorização no app 99Food de produção" if "10101" in texto else texto[:200],
            }
        resultado[mid] = info
    return jsonify({"disponivel": True, "lojas": resultado})


@app.post("/api/lojas")
@requer_super_admin
def criar_loja():
    """Cadastra a loja no cliente informado (`cliente_id`) ou, sem ele, no cliente da loja ativa."""
    dados = request.get_json(silent=True) or {}
    nome = str(dados.get("nome", "")).strip()
    merchant_id = str(dados.get("merchant_id", "")).strip()
    plataforma = (str(dados.get("plataforma", "ifood")).strip().lower() or "ifood")
    if plataforma not in ("ifood", "99food"):
        raise ValueError("plataforma deve ser 'ifood' ou '99food'.")
    if not nome or not merchant_id:
        # merchant_id = merchant UUID (iFood) OU app_shop_id (99Food)
        raise ValueError("Informe o nome e o identificador da loja.")
    cliente_id = str(dados.get("cliente_id") or "").strip() or _cliente_da_loja(_merchant_id())

    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/lojas",
        headers={**_supabase_headers(), "Prefer": "return=representation"},
        json={"nome": nome, "merchant_id": merchant_id, "plataforma": plataforma, "cliente_id": cliente_id},
        timeout=10,
    )
    resp.raise_for_status()
    registrar_auditoria(g.usuario["nome"], "criar_loja", detalhe=f"{nome} ({merchant_id}) [{plataforma}]")
    return jsonify(resp.json()[0]), 201


@app.patch("/api/lojas/<loja_id>")
@requer_super_admin
def renomear_loja(loja_id):
    """Troca o nome de exibição da loja (o merchant_id e a plataforma não mudam)."""
    dados = request.get_json(silent=True) or {}
    nome = " ".join(str(dados.get("nome", "")).split())
    if not nome:
        raise ValueError("Informe o nome da loja.")
    anterior = str(dados.get("nome_anterior", "")).strip()
    resp = requests.patch(
        f"{SUPABASE_URL}/rest/v1/lojas",
        headers={**_supabase_headers(), "Prefer": "return=representation"},
        params={"id": f"eq.{loja_id}"},
        json={"nome": nome},
        timeout=10,
    )
    resp.raise_for_status()
    if not resp.json():
        raise ValueError("Loja não encontrada.")
    loja = resp.json()[0]
    registrar_auditoria(
        g.usuario["nome"], "renomear_loja", item_id=loja_id, nome=nome,
        merchant_id=loja.get("merchant_id"), valor_de=anterior, valor_para=nome,
    )
    return jsonify(loja)


@app.delete("/api/lojas/<loja_id>")
@requer_super_admin
def remover_loja(loja_id):
    dados = request.get_json(silent=True) or {}
    nome = str(dados.get("nome", "")).strip()
    resp = requests.delete(
        f"{SUPABASE_URL}/rest/v1/lojas",
        headers=_supabase_headers(),
        params={"id": f"eq.{loja_id}"},
        timeout=10,
    )
    resp.raise_for_status()
    registrar_auditoria(g.usuario["nome"], "remover_loja", item_id=loja_id, nome=nome)
    return jsonify({"ok": True})


@app.get("/api/loja/detalhes")
@requer_login
def get_loja_detalhes():
    """Detalhes completos da loja atual no iFood: razão social, endereço, tipo, status e
    canais de venda configurados."""
    merchant_id = _merchant_id()
    return jsonify(com_retry(get_merchant_details, merchant_id))


@app.get("/api/loja/disponibilidade")
@requer_login
def get_loja_disponibilidade():
    """Se a loja está apta a receber pedido agora (por operação/canal de venda), e se não,
    por quê — vem direto do endpoint de status do iFood."""
    merchant_id = _merchant_id()
    return jsonify(com_retry(get_merchant_status, merchant_id))


@app.post("/api/imagens")
@requer_papel(*PAPEIS_QUE_PODEM_CRIAR_ITEM)
def enviar_imagem():
    """Recebe a imagem em base64 (data URL) do front e devolve o imagePath do iFood, para
    usar ao criar/editar um item ou uma opção de complemento."""
    dados = request.get_json(silent=True) or {}
    imagem = str(dados.get("imagem", "")).strip()
    if not imagem.startswith("data:image/"):
        raise ValueError("Envie a imagem como data URL (ex: data:image/png;base64,....)")

    merchant_id = _merchant_id()
    caminho = com_retry(upload_image, merchant_id, imagem)
    return jsonify({"imagem_path": caminho}), 201


@app.get("/api/catalogo")
@requer_login
def get_catalogo():
    merchant_id = _merchant_id()
    catalog_id = _catalog_id(merchant_id)
    categorias = com_retry(list_categories, merchant_id, catalog_id, include_items=True)
    itens = []
    for cat in categorias:
        for item in cat.get("items", []):
            itens.append(
                {
                    "itemId": item["id"],
                    "productId": item.get("productId"),
                    "categoria": cat["name"],
                    "categoryId": cat["id"],
                    "nome": item.get("name"),
                    "descricao": item.get("description") or "",
                    "codigo_pdv": item.get("externalCode"),
                    "preco": item.get("price", {}).get("value"),
                    "status": item.get("status"),
                    "foto": item.get("imagePath"),
                }
            )
    nomes_categorias = sorted({c["name"] for c in categorias})
    logger.info(
        "catálogo carregado do iFood: merchant=%s catalog=%s categorias=%d itens=%d",
        merchant_id, catalog_id, len(categorias), len(itens),
    )
    return jsonify({"itens": itens, "categorias": nomes_categorias})


@app.get("/api/horario-funcionamento")
@requer_login
def get_horario_funcionamento():
    merchant_id = _merchant_id()
    return jsonify(com_retry(get_opening_hours, merchant_id))


@app.put("/api/horario-funcionamento")
@requer_papel("administrador", "gerente")
def definir_horario_funcionamento():
    """Substitui a semana inteira de horário de funcionamento da loja de uma vez."""
    dados = request.get_json(silent=True) or {}
    turnos = dados.get("turnos") or []
    dias_validos = {"MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY", "SUNDAY"}

    if not isinstance(turnos, list) or not turnos:
        raise ValueError("Informe ao menos um turno")
    for turno in turnos:
        if turno.get("dayOfWeek") not in dias_validos:
            raise ValueError("dayOfWeek deve ser um dia da semana em inglês maiúsculo (ex: MONDAY)")
        if not turno.get("start"):
            raise ValueError("Cada turno precisa de start (HH:MM:SS)")
        if not isinstance(turno.get("duration"), int) or turno["duration"] <= 0:
            raise ValueError("Cada turno precisa de duration em minutos (inteiro positivo)")

    merchant_id = _merchant_id()
    resultado = com_retry(set_opening_hours, merchant_id, turnos)
    registrar_auditoria(g.usuario["nome"], "definir_horario_funcionamento", detalhe=f"{len(turnos)} turno(s)")
    return jsonify(resultado)


@app.post("/api/interrupcoes")
@requer_papel("administrador", "gerente")
def criar_interrupcao():
    """Fecha a loja temporariamente (ex: sem entregador disponível, cozinha travada)."""
    dados = request.get_json(silent=True) or {}
    descricao = str(dados.get("descricao", "")).strip()
    inicio = str(dados.get("inicio", "")).strip()
    fim = str(dados.get("fim", "")).strip()
    if not descricao or not inicio or not fim:
        raise ValueError("descricao, inicio e fim são obrigatórios (inicio/fim em ISO 8601)")

    merchant_id = _merchant_id()
    resultado = com_retry(create_interruption, merchant_id, descricao, inicio, fim)
    registrar_auditoria(g.usuario["nome"], "criar_interrupcao", detalhe=f"{descricao} ({inicio} - {fim})")
    return jsonify(resultado), 201


@app.delete("/api/interrupcoes/<interrupcao_id>")
@requer_papel("administrador", "gerente")
def excluir_interrupcao(interrupcao_id):
    merchant_id = _merchant_id()
    # O iFood bloqueia remover uma interrupção recém-criada por ~5s (409
    # RecentlyCreatedInterruption). com_retry espera e tenta de novo sozinho, então o botão
    # "Remover" funciona mesmo que o usuário clique logo após criar (importante na homologação).
    com_retry(
        delete_interruption,
        merchant_id,
        interrupcao_id,
        tentativas=6,
        conflitos_reprocessaveis=("RecentlyCreatedInterruption",),
    )
    registrar_auditoria(g.usuario["nome"], "excluir_interrupcao", item_id=interrupcao_id)
    return jsonify({"ok": True})


@app.get("/api/interrupcoes")
@requer_login
def get_interrupcoes():
    merchant_id = _merchant_id()
    return jsonify(com_retry(list_interruptions, merchant_id))


IMAGEM_IFOOD_BASE = "https://static-images.ifood.com.br/pratos/"


def _complementos(acao, **kw):
    """Espelho local dos complementos em `public.complementos` (best-effort). O iFood devolve
    `options: []` vazio ao listar grupos, então sem isso um complemento criado some da tela
    no próximo refresh. Falha aqui nunca derruba a ação real no iFood."""
    if not SUPABASE_CONFIGURADO:
        return []
    try:
        url = f"{SUPABASE_URL}/rest/v1/complementos"
        if acao == "listar":
            resp = requests.get(url, headers=_supabase_headers(), params={"select": "*", "merchant_id": f"eq.{kw['merchant_id']}"}, timeout=10)
        elif acao == "salvar":
            resp = requests.post(
                url,
                headers={**_supabase_headers(), "Prefer": "resolution=merge-duplicates"},
                json=kw["linha"],
                timeout=10,
            )
        elif acao == "atualizar":
            campo, valor = kw["filtro"]
            resp = requests.patch(url, headers=_supabase_headers(), params={campo: f"eq.{valor}"}, json={**kw["campos"], "atualizado_em": _agora_iso()}, timeout=10)
        elif acao == "excluir":
            resp = requests.delete(url, headers=_supabase_headers(), params={"product_id": f"eq.{kw['product_id']}"}, timeout=10)
        else:
            return []
        resp.raise_for_status()
        return resp.json() if acao == "listar" else []
    except requests.exceptions.RequestException as exc:
        logger.warning("Espelho de complementos (%s) falhou: %s", acao, exc)
        return []


def _opcao_do_espelho(linha):
    imagem = linha.get("imagem_path") or ""
    if imagem and not imagem.startswith("http"):
        imagem = IMAGEM_IFOOD_BASE + imagem
    return {
        "id": linha.get("option_id") or linha["product_id"],
        "productId": linha["product_id"],
        "name": linha.get("nome"),
        "status": linha.get("status") or "AVAILABLE",
        "price": {"value": float(linha["preco"]) if linha.get("preco") is not None else None},
        "externalCode": linha.get("codigo_pdv") or "",
        "imagePath": imagem,
    }


@app.get("/api/grupos-opcao")
@requer_login
def get_grupos_opcao():
    merchant_id = _merchant_id()
    grupos = com_retry(list_option_groups, merchant_id)
    espelho = _complementos("listar", merchant_id=merchant_id)
    for grupo in grupos:
        opcoes = list(grupo.get("options") or [])
        ja_tem = {o.get("productId") for o in opcoes}
        for linha in espelho:
            if linha["grupo_id"] == grupo["id"] and linha["product_id"] not in ja_tem:
                opcoes.append(_opcao_do_espelho(linha))
        grupo["options"] = opcoes
    return jsonify(grupos)


@app.post("/api/grupos-opcao")
@requer_papel(*PAPEIS_QUE_PODEM_CRIAR_ITEM)
def criar_grupo_opcao():
    dados = request.get_json(silent=True) or {}
    nome = str(dados.get("nome", "")).strip()
    if not nome:
        raise ValueError("nome é obrigatório")
    merchant_id = _merchant_id()
    resultado = com_retry(create_option_group, merchant_id, nome)
    registrar_auditoria(g.usuario["nome"], "criar_grupo_opcao", item_id=resultado.get("id", ""), nome=nome)
    return jsonify(resultado), 201


@app.delete("/api/grupos-opcao/<grupo_id>")
@requer_papel("administrador")
def excluir_grupo_opcao(grupo_id):
    merchant_id = _merchant_id()
    com_retry(delete_option_group, merchant_id, grupo_id)
    registrar_auditoria(g.usuario["nome"], "excluir_grupo_opcao", item_id=grupo_id)
    return jsonify({"ok": True})


@app.post("/api/grupos-opcao/<grupo_id>/opcoes")
@requer_papel(*PAPEIS_QUE_PODEM_CRIAR_ITEM)
def criar_opcao(grupo_id):
    dados = request.get_json(silent=True) or {}
    nome = str(dados.get("nome", "")).strip()
    if not nome:
        raise ValueError("nome é obrigatório")
    try:
        preco = float(str(dados.get("preco", "0")).replace(",", "."))
    except ValueError:
        return jsonify({"erro": "Preço inválido"}), 400
    codigo_pdv = str(dados.get("codigo_pdv", "")).strip()
    imagem_path = str(dados.get("imagem_path", "")).strip() or None

    merchant_id = _merchant_id()
    resultado = com_retry(create_option, merchant_id, grupo_id, nome, preco, codigo_pdv, image_path=imagem_path)
    product_id = resultado.get("productId") or (resultado.get("product") or {}).get("id")
    if product_id:
        _complementos(
            "salvar",
            linha={
                "product_id": product_id,
                "option_id": resultado.get("id") or resultado.get("optionId"),
                "merchant_id": merchant_id,
                "grupo_id": grupo_id,
                "nome": nome,
                "preco": preco,
                "codigo_pdv": codigo_pdv,
                "status": "AVAILABLE",
                "imagem_path": imagem_path,
            },
        )
    registrar_auditoria(g.usuario["nome"], "criar_opcao", item_id=resultado.get("productId", ""), nome=nome, detalhe=f"grupo {grupo_id}")
    return jsonify(resultado), 201


@app.patch("/api/grupos-opcao/<grupo_id>/opcoes/<option_id>/status")
@requer_login
def alterar_status_opcao(grupo_id, option_id):
    """Pausa/despausa uma opção (complemento) sem excluí-la. `option_id` aqui é o `id` da
    opção devolvido por `criar_opcao` — não o `productId` (esse é usado só pra excluir)."""
    dados = request.get_json(silent=True) or {}
    status = dados.get("status")
    nome = str(dados.get("nome", "")).strip()
    codigo_pdv = str(dados.get("codigo_pdv", "")).strip()
    motivo = str(dados.get("motivo", "")).strip()[:MOTIVO_MAX]
    if status not in ("AVAILABLE", "UNAVAILABLE"):
        raise ValueError("status deve ser AVAILABLE ou UNAVAILABLE")
    minutos = _prazo_pausa(dados) if status == "UNAVAILABLE" else None

    merchant_id = _merchant_id()
    com_retry(update_option_status, merchant_id, option_id, status)
    _complementos("atualizar", filtro=("option_id", option_id), campos={"status": status})
    _registrar_mudanca_pausa(
        merchant_id, "ifood", "opcao", option_id, status, g.usuario["nome"], nome, codigo_pdv,
        grupo_id=grupo_id, minutos=minutos, motivo=motivo,
    )
    detalhe = f"grupo {grupo_id}"
    if status == "UNAVAILABLE":
        detalhe += f" · {_descrever_pausa(motivo, minutos)}"
    registrar_auditoria(
        g.usuario["nome"],
        "pausar_opcao" if status == "UNAVAILABLE" else "despausar_opcao",
        item_id=option_id,
        nome=nome,
        codigo_pdv=codigo_pdv,
        detalhe=detalhe,
    )
    return jsonify({"optionId": option_id, "status": status, "minutos": minutos})


@app.patch("/api/grupos-opcao/opcoes/<product_id>")
@requer_papel(*PAPEIS_QUE_PODEM_CRIAR_ITEM)
def editar_opcao(product_id):
    """Edita nome, foto e/ou preço de uma opção (complemento) já existente. `product_id` é o
    `productId` devolvido por `criar_opcao` (mesmo id usado pra excluir). Diferente de item,
    aqui são dois endpoints do iFood por baixo (`edit_option` pra nome/foto, `update_option_price`
    pro preço) — chamamos os dois quando os dois campos vêm juntos, igual o front sempre manda."""
    dados = request.get_json(silent=True) or {}
    nome = str(dados.get("nome", "")).strip()
    imagem_path = str(dados.get("imagem_path", "")).strip()
    nome_anterior = str(dados.get("nome_anterior", "")).strip()
    operador = g.usuario["nome"]

    if not nome:
        raise ValueError("nome é obrigatório")
    if not imagem_path:
        raise ValueError("imagem_path é obrigatório — reenvie o path atual da opção se a foto não mudou.")

    # Complemento recarregado do espelho volta com a URL completa da foto; o iFood quer o path.
    if imagem_path.startswith(IMAGEM_IFOOD_BASE):
        imagem_path = imagem_path[len(IMAGEM_IFOOD_BASE):]

    merchant_id = _merchant_id()
    resultado = com_retry(edit_option, merchant_id, product_id, nome, imagem_path)
    campos_espelho = {"nome": nome, "imagem_path": imagem_path}

    preco_bruto = dados.get("preco")
    if preco_bruto not in (None, ""):
        try:
            preco = float(str(preco_bruto).replace(",", "."))
        except ValueError:
            raise ValueError("Preço inválido")
        if preco <= 0:
            raise ValueError("Preço deve ser maior que zero")
        option_id = str(dados.get("option_id", "")).strip()
        if not option_id or option_id == product_id:
            raise ValueError("option_id é obrigatório pra alterar o preço do complemento (PATCH options/price).")
        com_retry(update_option_price, merchant_id, option_id, preco)
        resultado["preco"] = preco
        campos_espelho["preco"] = preco
    _complementos("atualizar", filtro=("product_id", product_id), campos=campos_espelho)

    registrar_auditoria(
        operador,
        "editar_opcao",
        item_id=product_id,
        nome=nome,
        detalhe=f"antes: {nome_anterior or '—'}",
    )
    return jsonify(resultado)


@app.delete("/api/grupos-opcao/<grupo_id>/opcoes/<option_product_id>")
@requer_papel("administrador")
def excluir_opcao(grupo_id, option_product_id):
    merchant_id = _merchant_id()
    com_retry(delete_option, merchant_id, grupo_id, option_product_id)
    _complementos("excluir", product_id=option_product_id)
    registrar_auditoria(g.usuario["nome"], "excluir_opcao", item_id=option_product_id, detalhe=f"grupo {grupo_id}")
    return jsonify({"ok": True})


@app.post("/api/itens")
@requer_papel(*PAPEIS_QUE_PODEM_CRIAR_ITEM)
def criar_item():
    """Cria um item novo. Só administrador/gerente pode — e agora isso é checado de verdade
    contra o papel cadastrado no Supabase (não é mais autodeclarado pelo front)."""
    dados = request.get_json(silent=True) or {}
    operador = g.usuario["nome"]

    faltando = [c for c in CAMPOS_OBRIGATORIOS if not str(dados.get(c, "")).strip()]
    if faltando:
        return jsonify({"erro": "Campos obrigatórios não preenchidos", "campos": faltando}), 400

    try:
        preco = float(str(dados["preco"]).replace(",", "."))
    except ValueError:
        return jsonify({"erro": "Preço inválido"}), 400
    if preco <= 0:
        return jsonify({"erro": "Preço deve ser maior que zero"}), 400

    merchant_id = _merchant_id()
    catalog_id = _catalog_id(merchant_id)
    categorias_existentes = com_retry(list_categories, merchant_id, catalog_id)
    category_id = _categoria_id(dados["categoria"], categorias_existentes, merchant_id, catalog_id)

    item_id = str(uuid.uuid4())
    nome = dados["nome"].strip()
    codigo_pdv = str(dados["codigo_pdv"]).strip()
    imagem_path = str(dados.get("imagem_path", "")).strip() or None

    resultado = com_retry(
        upsert_item,
        merchant_id=merchant_id,
        item_id=item_id,
        product_id=str(uuid.uuid4()),
        category_id=category_id,
        name=nome,
        price=preco,
        external_code=codigo_pdv,
        available=True,
        image_path=imagem_path,
    )
    registrar_auditoria(operador, "criar_item", item_id=item_id, codigo_pdv=codigo_pdv, nome=nome, detalhe=f"preço R$ {preco:.2f}")
    return jsonify(resultado), 201


@app.patch("/api/itens/<item_id>")
@requer_papel(*PAPEIS_QUE_PODEM_CRIAR_ITEM)
def editar_item(item_id):
    """Edita nome/preço/código PDV/foto de um item já existente. O PUT do iFood substitui o
    item inteiro (não é um PATCH de verdade), então o front precisa mandar de volta
    product_id/category_id/status que já tem na linha da tabela do catálogo — senão a gente
    recria o item com dados incompletos."""
    dados = request.get_json(silent=True) or {}
    operador = g.usuario["nome"]

    obrigatorios = ["product_id", "category_id", "nome", "preco", "codigo_pdv", "status"]
    faltando = [c for c in obrigatorios if str(dados.get(c, "")).strip() == ""]
    if faltando:
        return jsonify({"erro": "Campos obrigatórios não preenchidos", "campos": faltando}), 400

    try:
        preco = float(str(dados["preco"]).replace(",", "."))
    except ValueError:
        return jsonify({"erro": "Preço inválido"}), 400
    if preco <= 0:
        return jsonify({"erro": "Preço deve ser maior que zero"}), 400
    if dados["status"] not in ("AVAILABLE", "UNAVAILABLE"):
        raise ValueError("status deve ser AVAILABLE ou UNAVAILABLE")

    # Homologação iFood: alteração de preço TEM que sair por `PATCH .../items/price`. O PUT
    # (único jeito de trocar nome/foto) vai com o preço que o item já tinha, e o preço novo
    # segue logo depois pelo PATCH dedicado.
    preco_atual = preco
    if str(dados.get("preco_atual", "")).strip():
        try:
            preco_atual = float(str(dados["preco_atual"]).replace(",", "."))
        except ValueError:
            return jsonify({"erro": "preco_atual inválido"}), 400

    merchant_id = _merchant_id()
    nome = str(dados["nome"]).strip()
    codigo_pdv = str(dados["codigo_pdv"]).strip()
    imagem_path = str(dados.get("imagem_path", "")).strip() or None

    resultado = com_retry(
        upsert_item,
        merchant_id=merchant_id,
        item_id=item_id,
        product_id=str(dados["product_id"]),
        category_id=str(dados["category_id"]),
        name=nome,
        price=preco_atual,
        external_code=codigo_pdv,
        available=dados["status"] == "AVAILABLE",
        image_path=imagem_path,
    )
    if round(preco, 2) != round(preco_atual, 2):
        com_retry(update_item_price, merchant_id, item_id, preco)
    registrar_auditoria(operador, "editar_item", item_id=item_id, codigo_pdv=codigo_pdv, nome=nome, detalhe=f"preço R$ {preco:.2f}")
    return jsonify(resultado)


@app.get("/api/categorias")
@requer_login
def get_categorias():
    merchant_id = _merchant_id()
    catalog_id = _catalog_id(merchant_id)
    categorias = com_retry(list_categories, merchant_id, catalog_id)
    return jsonify(
        [{"id": c["id"], "nome": c["name"], "status": c.get("status"), "sequencia": c.get("sequence", 0)} for c in categorias]
    )


@app.get("/api/categorias/<categoria_id>")
@requer_login
def get_categoria(categoria_id):
    merchant_id = _merchant_id()
    catalog_id = _catalog_id(merchant_id)
    return jsonify(com_retry(get_category, merchant_id, catalog_id, categoria_id))


@app.post("/api/categorias")
@requer_papel(*PAPEIS_QUE_PODEM_CRIAR_ITEM)
def criar_categoria_dedicada():
    dados = request.get_json(silent=True) or {}
    nome = str(dados.get("nome", "")).strip()
    if not nome:
        raise ValueError("nome é obrigatório")

    merchant_id = _merchant_id()
    catalog_id = _catalog_id(merchant_id)
    resultado = com_retry(create_category, merchant_id, catalog_id, name=nome)
    registrar_auditoria(g.usuario["nome"], "criar_categoria", item_id=resultado.get("categoryId") or resultado.get("id", ""), nome=nome)
    return jsonify(resultado), 201


@app.patch("/api/categorias/<categoria_id>")
@requer_papel(*PAPEIS_QUE_PODEM_CRIAR_ITEM)
def editar_categoria(categoria_id):
    """Edita nome/status/sequência de uma categoria (ex: pausar a categoria inteira,
    o que pausa em cascata todos os itens dela no iFood)."""
    dados = request.get_json(silent=True) or {}
    operador = g.usuario["nome"]

    campos = {}
    if "nome" in dados and str(dados["nome"]).strip():
        campos["name"] = str(dados["nome"]).strip()
    if "status" in dados:
        if dados["status"] not in ("AVAILABLE", "PAUSED"):
            raise ValueError("status da categoria deve ser AVAILABLE ou PAUSED")
        campos["status"] = dados["status"]
    if "sequencia" in dados:
        campos["sequence"] = int(dados["sequencia"])
    if not campos:
        raise ValueError("Informe ao menos um campo pra editar (nome, status ou sequencia)")

    merchant_id = _merchant_id()
    catalog_id = _catalog_id(merchant_id)
    resultado = com_retry(edit_category, merchant_id, catalog_id, categoria_id, **campos)
    registrar_auditoria(operador, "editar_categoria", item_id=categoria_id, detalhe=str(campos))
    return jsonify(resultado)


@app.delete("/api/categorias/<categoria_id>")
@requer_papel("administrador")
def excluir_categoria(categoria_id):
    merchant_id = _merchant_id()
    com_retry(delete_category, merchant_id, categoria_id)
    registrar_auditoria(g.usuario["nome"], "excluir_categoria", item_id=categoria_id)
    return jsonify({"ok": True})


@app.post("/api/itens/combo")
@requer_papel(*PAPEIS_QUE_PODEM_CRIAR_ITEM)
def criar_combo():
    """Cria um item do tipo COMBO_V2 compondo grupos de opção que já existem no catálogo
    (descubra os ids em GET /api/grupos-opcao). Formato do payload de combo inferido a
    partir de doc pública do iFood, não confirmado 1:1 contra o Request body oficial —
    testar contra o sandbox antes de confiar em produção."""
    dados = request.get_json(silent=True) or {}
    operador = g.usuario["nome"]

    faltando = [c for c in ("nome", "categoria", "preco", "codigo_pdv", "grupos_opcao") if not dados.get(c)]
    if faltando:
        return jsonify({"erro": "Campos obrigatórios não preenchidos", "campos": faltando}), 400

    grupos = dados["grupos_opcao"]
    if not isinstance(grupos, list) or not grupos:
        raise ValueError("Informe ao menos um grupo em grupos_opcao")
    if sum(1 for grupo in grupos if grupo.get("principal")) != 1:
        raise ValueError("Exatamente um item de grupos_opcao precisa ter principal=true")

    try:
        preco = float(str(dados["preco"]).replace(",", "."))
    except ValueError:
        return jsonify({"erro": "Preço inválido"}), 400
    if preco <= 0:
        return jsonify({"erro": "Preço deve ser maior que zero"}), 400

    merchant_id = _merchant_id()
    catalog_id = _catalog_id(merchant_id)
    categorias_existentes = com_retry(list_categories, merchant_id, catalog_id)
    category_id = _categoria_id(dados["categoria"], categorias_existentes, merchant_id, catalog_id)

    item_id = str(uuid.uuid4())
    nome = dados["nome"].strip()
    codigo_pdv = str(dados["codigo_pdv"]).strip()

    resultado = com_retry(
        create_combo,
        merchant_id=merchant_id,
        item_id=item_id,
        product_id=str(uuid.uuid4()),
        category_id=category_id,
        name=nome,
        price=preco,
        external_code=codigo_pdv,
        grupos_opcao=grupos,
    )
    registrar_auditoria(operador, "criar_combo", item_id=item_id, codigo_pdv=codigo_pdv, nome=nome, detalhe=f"preço R$ {preco:.2f}")
    return jsonify(resultado), 201


# --------------------------------------------------------------------------- Pausas com motivo/prazo
# Cada pausa feita pelo painel vira uma linha em `public.pausas` (sql/010). Com `volta_em`, é uma
# pausa temporária que o worker desfaz sozinho; sem, fica até alguém reativar. Tudo aqui é
# best-effort: se a tabela não existir, a pausa no iFood/99 continua valendo, só não tem prazo.

PRAZO_MAXIMO_PAUSA_MIN = 7 * 24 * 60
MOTIVO_MAX = 120


def _prazo_pausa(dados):
    """`minutos` do corpo da requisição: None/0 = pausa manual (sem prazo)."""
    minutos = dados.get("minutos")
    if minutos in (None, "", 0, "0"):
        return None
    try:
        minutos = int(minutos)
    except (TypeError, ValueError):
        raise ValueError("minutos deve ser um número inteiro")
    if not 1 <= minutos <= PRAZO_MAXIMO_PAUSA_MIN:
        raise ValueError("A pausa temporária vai de 1 minuto a 7 dias")
    return minutos


def _descrever_pausa(motivo, minutos):
    partes = []
    if motivo:
        partes.append(f"motivo: {motivo}")
    if minutos:
        horas, resto = divmod(minutos, 60)
        duracao = f"{horas}h{resto:02d}" if horas and resto else (f"{horas}h" if horas else f"{resto}min")
        partes.append(f"volta sozinho em {duracao}")
    else:
        partes.append("sem prazo")
    return " · ".join(partes)


def _pausas_rest(metodo, params, corpo=None, prefer=None):
    headers = _supabase_headers()
    if prefer:
        headers = {**headers, "Prefer": prefer}
    resp = requests.request(metodo, f"{SUPABASE_URL}/rest/v1/pausas", headers=headers, params=params, json=corpo, timeout=10)
    resp.raise_for_status()
    return resp.json() if resp.content else []


def _registrar_mudanca_pausa(merchant_id, plataforma, tipo, alvo_id, status, operador, nome="", codigo_pdv="",
                             grupo_id=None, minutos=None, motivo=""):
    """Abre (UNAVAILABLE) ou encerra (AVAILABLE) a pausa ativa do alvo. Uma pausa nova fecha a
    anterior do mesmo alvo — repausar com outro prazo substitui, não acumula."""
    if not SUPABASE_CONFIGURADO:
        return
    agora = _agora_iso()
    filtro_ativo = {
        "merchant_id": f"eq.{merchant_id}",
        "tipo": f"eq.{tipo}",
        "alvo_id": f"eq.{alvo_id}",
        "encerrada_em": "is.null",
    }
    try:
        _pausas_rest("PATCH", filtro_ativo, {"encerrada_em": agora, "encerrada_por": operador})
        if status == "UNAVAILABLE":
            volta_em = (datetime.now(timezone.utc) + timedelta(minutes=minutos)).isoformat() if minutos else None
            _pausas_rest(
                "POST",
                None,
                {
                    "merchant_id": merchant_id,
                    "plataforma": plataforma,
                    "tipo": tipo,
                    "alvo_id": alvo_id,
                    "grupo_id": grupo_id,
                    "nome": nome,
                    "codigo_pdv": codigo_pdv,
                    "motivo": motivo,
                    "pausado_por": operador,
                    "volta_em": volta_em,
                },
            )
    except requests.exceptions.RequestException as exc:
        logger.warning("Registro de pausa falhou (rodou a migration 010?): %s", exc)


def _definir_status_alvo(plataforma, merchant_id, tipo, alvo_id, status):
    if plataforma == "99food":
        if not (food99 and FOOD99_CONFIGURADO):
            raise RuntimeError("99Food não configurado no servidor")
        food99.update_item_status(merchant_id, alvo_id, disponivel=(status == "AVAILABLE"))
    elif tipo == "opcao":
        com_retry(update_option_status, merchant_id, alvo_id, status)
        _complementos("atualizar", filtro=("option_id", alvo_id), campos={"status": status})
    else:
        com_retry(update_item_status, merchant_id, alvo_id, status)


def reativar_pausas_vencidas(merchant_id=None, limite=50):
    """Despausa o que passou do `volta_em`. Chamado pelo worker a cada ciclo e, de carona, ao abrir
    a tela de Rupturas (pra funcionar mesmo sem o worker no ar). Cada linha é "reservada" com um
    PATCH condicionado a encerrada_em nulo antes de chamar a plataforma, então o worker e o painel
    rodando juntos não reativam nem auditam o mesmo item duas vezes."""
    if not SUPABASE_CONFIGURADO:
        return 0
    params = {
        "select": "*",
        "encerrada_em": "is.null",
        "volta_em": f"lte.{_agora_iso()}",
        "order": "volta_em.asc",
        "limit": str(limite),
    }
    if merchant_id:
        params["merchant_id"] = f"eq.{merchant_id}"
    try:
        vencidas = _pausas_rest("GET", params)
    except requests.exceptions.RequestException as exc:
        logger.warning("Não consegui ler pausas vencidas (rodou a migration 010?): %s", exc)
        return 0

    reativadas = 0
    for pausa in vencidas:
        try:
            reservada = _pausas_rest(
                "PATCH",
                {"id": f"eq.{pausa['id']}", "encerrada_em": "is.null"},
                {"encerrada_em": _agora_iso(), "encerrada_por": "automático"},
                prefer="return=representation",
            )
        except requests.exceptions.RequestException as exc:
            logger.warning("Não consegui reservar a pausa %s: %s", pausa["id"], exc)
            continue
        if not reservada:
            continue  # outro processo já pegou
        try:
            _definir_status_alvo(pausa["plataforma"], pausa["merchant_id"], pausa["tipo"], pausa["alvo_id"], "AVAILABLE")
        except Exception as exc:
            logger.error("Falha ao reativar %s (%s): %s", pausa.get("nome"), pausa["alvo_id"], exc)
            # Devolve a pausa pra fila: o próximo ciclo tenta de novo.
            try:
                _pausas_rest("PATCH", {"id": f"eq.{pausa['id']}"}, {"encerrada_em": None, "encerrada_por": None, "erro_reativacao": str(exc)[:300]})
            except requests.exceptions.RequestException:
                pass
            continue
        registrar_auditoria(
            "sistema (pausa programada)",
            "reativar_automatico" if pausa["tipo"] == "item" else "reativar_opcao_automatico",
            item_id=pausa["alvo_id"],
            codigo_pdv=pausa.get("codigo_pdv") or "",
            nome=pausa.get("nome") or "",
            detalhe=f"pausado por {pausa.get('pausado_por') or '?'}" + (f" · motivo: {pausa['motivo']}" if pausa.get("motivo") else ""),
            merchant_id=pausa["merchant_id"],
        )
        reativadas += 1
        time.sleep(PAUSA_ENTRE_CHAMADAS)
    return reativadas


@app.get("/api/pausas")
@requer_login
def get_pausas():
    """Rupturas ativas da loja: o que está pausado pelo painel, por quem, por quê e até quando."""
    merchant_id = _merchant_id()
    reativadas = reativar_pausas_vencidas(merchant_id, limite=10)
    if not SUPABASE_CONFIGURADO:
        return jsonify({"pausas": [], "reativadas": 0, "disponivel": False})
    try:
        pausas = _pausas_rest(
            "GET",
            {"select": "*", "merchant_id": f"eq.{merchant_id}", "encerrada_em": "is.null", "order": "pausado_em.desc"},
        )
    except requests.exceptions.RequestException as exc:
        logger.warning("Não consegui listar pausas (rodou a migration 010?): %s", exc)
        return jsonify({"pausas": [], "reativadas": reativadas, "disponivel": False})
    return jsonify({"pausas": pausas, "reativadas": reativadas, "disponivel": True})


@app.get("/api/pausas/relatorio")
@requer_login
def get_relatorio_pausas():
    """Todas as pausas da loja que tocaram o período [de, ate] (instantes ISO com fuso, o front
    manda meia-noite local): começaram antes do fim e não tinham terminado antes do início.
    Inclui as ainda ativas. As agregações (ranking, tempo fora do ar) são feitas no front."""
    merchant_id = _merchant_id()
    de, ate = _iso_para_dt(request.args.get("de")), _iso_para_dt(request.args.get("ate"))
    if not de or not ate or de.tzinfo is None or ate.tzinfo is None or de >= ate:
        return jsonify({"erro": "Informe ?de= e ?ate= como data/hora ISO com fuso, com de < ate."}), 400
    if not SUPABASE_CONFIGURADO:
        return jsonify({"pausas": [], "disponivel": False})
    try:
        pausas = _pausas_rest(
            "GET",
            {
                "select": "*",
                "merchant_id": f"eq.{merchant_id}",
                "pausado_em": f"lt.{ate.isoformat()}",
                "or": f"(encerrada_em.is.null,encerrada_em.gte.{de.isoformat()})",
                "order": "pausado_em.desc",
                "limit": 5000,
            },
        )
    except requests.exceptions.RequestException as exc:
        logger.warning("Não consegui montar o relatório de pausas: %s", exc)
        return jsonify({"pausas": [], "disponivel": False})
    return jsonify({"pausas": pausas, "disponivel": True})


# Quem pausa direto no portal/app do parceiro não passa pelo painel, e nem o iFood nem o 99 contam
# pela API quem foi nem quando (o item vem só com status=pausado). O máximo honesto é: na primeira
# vez que o painel lê o cardápio e vê o item pausado sem registro, abre uma pausa em nome do
# "Portal do 99/iFood" com `pausado_em` = hora da detecção; quando o item reaparece disponível sem
# ninguém ter reativado pelo painel, fecha em nome do portal. O front mostra "detectado" em vez de
# "pausou" pra essas linhas.
AUTOR_PORTAL = {"99food": "Portal do 99", "ifood": "Portal do iFood"}
# O catálogo lido pode estar até ~1 min atrasado (cache do 99): uma pausa aberta/fechada pelo
# painel há menos que isso não é contrariada pelo que o catálogo diz.
JANELA_CATALOGO_VELHO = timedelta(minutes=3)


def _iso_para_dt(valor):
    try:
        return datetime.fromisoformat(str(valor).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


@app.post("/api/pausas/sincronizar")
@requer_login
def sincronizar_pausas():
    """Recebe o status do cardápio que o painel acabou de ler e registra o que mudou fora dele."""
    merchant_id = _merchant_id()
    dados = request.get_json(silent=True) or {}
    plataforma = "99food" if dados.get("plataforma") == "99food" else "ifood"
    autor = AUTOR_PORTAL[plataforma]
    pausados = [p for p in (dados.get("pausados") or [])[:500] if isinstance(p, dict) and p.get("id")]
    disponiveis = {str(i) for i in (dados.get("disponiveis") or [])[:2000] if i}
    if not SUPABASE_CONFIGURADO:
        return get_pausas.__wrapped__()

    agora = datetime.now(timezone.utc)
    try:
        abertas = _pausas_rest(
            "GET",
            {"select": "id,alvo_id,pausado_em", "merchant_id": f"eq.{merchant_id}", "tipo": "eq.item", "encerrada_em": "is.null"},
        )
        recentes = _pausas_rest(
            "GET",
            {
                "select": "alvo_id",
                "merchant_id": f"eq.{merchant_id}",
                "tipo": "eq.item",
                "encerrada_em": f"gte.{(agora - JANELA_CATALOGO_VELHO).isoformat()}",
            },
        )
    except requests.exceptions.RequestException as exc:
        logger.warning("Sincronizar pausas: não consegui ler a tabela pausas: %s", exc)
        return get_pausas.__wrapped__()

    abertas_por_alvo = {str(p["alvo_id"]): p for p in abertas}
    fechadas_agora = {str(p["alvo_id"]) for p in recentes}

    novas = []
    for p in pausados:
        alvo = str(p["id"])
        if alvo in abertas_por_alvo or alvo in fechadas_agora:
            continue
        novas.append(
            {
                "merchant_id": merchant_id,
                "plataforma": plataforma,
                "tipo": "item",
                "alvo_id": alvo,
                "nome": str(p.get("nome") or "")[:200],
                "codigo_pdv": str(p.get("codigo_pdv") or "")[:60],
                "motivo": "",
                "pausado_por": autor,
            }
        )

    voltaram = []
    for alvo, p in abertas_por_alvo.items():
        if alvo not in disponiveis:
            continue
        aberta_em = _iso_para_dt(p.get("pausado_em"))
        if aberta_em and agora - aberta_em < JANELA_CATALOGO_VELHO:
            continue
        voltaram.append(p)

    try:
        if novas:
            _pausas_rest("POST", None, novas)
        for p in voltaram:
            fechou = _pausas_rest(
                "PATCH",
                {"id": f"eq.{p['id']}", "encerrada_em": "is.null"},
                {"encerrada_em": _agora_iso(), "encerrada_por": autor},
                prefer="return=representation",
            )
            if fechou:
                f = fechou[0]
                registrar_auditoria(
                    autor,
                    "despausar_portal",
                    item_id=f["alvo_id"],
                    nome=f.get("nome") or "",
                    codigo_pdv=f.get("codigo_pdv") or "",
                    detalhe=f"reativado fora do painel · estava pausado por {f.get('pausado_por') or '?'}",
                    merchant_id=merchant_id,
                )
    except requests.exceptions.RequestException as exc:
        logger.warning("Sincronizar pausas falhou: %s", exc)

    for n in novas:
        registrar_auditoria(
            autor,
            "pausar_portal",
            item_id=n["alvo_id"],
            nome=n["nome"],
            codigo_pdv=n["codigo_pdv"],
            detalhe="pausado fora do painel (a plataforma não informa quem foi) · detectado agora",
            merchant_id=merchant_id,
        )
    return get_pausas.__wrapped__()


@app.patch("/api/pausas/<pausa_id>/motivo")
@requer_login
def informar_motivo_pausa(pausa_id):
    """Completa o "o que rolou" de uma pausa aberta — útil nas que vieram do portal sem motivo."""
    try:
        pausa_id = str(uuid.UUID(pausa_id))
    except ValueError:
        raise ValueError("Pausa inválida")
    dados = request.get_json(silent=True) or {}
    motivo = str(dados.get("motivo", "")).strip()[:MOTIVO_MAX]
    if not motivo:
        raise ValueError("Informe o motivo")
    if not SUPABASE_CONFIGURADO:
        raise RuntimeError("Registro de pausas não configurado no servidor")
    atualizadas = _pausas_rest(
        "PATCH",
        {"id": f"eq.{pausa_id}", "merchant_id": f"eq.{_merchant_id()}", "encerrada_em": "is.null"},
        {"motivo": motivo},
        prefer="return=representation",
    )
    if not atualizadas:
        raise ValueError("Essa pausa já foi encerrada")
    p = atualizadas[0]
    registrar_auditoria(
        g.usuario["nome"],
        "informar_motivo_pausa",
        item_id=p["alvo_id"],
        nome=p.get("nome") or "",
        codigo_pdv=p.get("codigo_pdv") or "",
        detalhe=f"motivo: {motivo} · pausado por {p.get('pausado_por') or '?'}",
    )
    return jsonify(p)


@app.patch("/api/itens/<item_id>/status")
@requer_login
def alterar_status(item_id):
    dados = request.get_json(silent=True) or {}
    status = dados.get("status")
    nome = str(dados.get("nome", "")).strip()
    codigo_pdv = str(dados.get("codigo_pdv", "")).strip()
    motivo = str(dados.get("motivo", "")).strip()[:MOTIVO_MAX]
    operador = g.usuario["nome"]
    if status not in ("AVAILABLE", "UNAVAILABLE"):
        raise ValueError("status deve ser AVAILABLE ou UNAVAILABLE")
    minutos = _prazo_pausa(dados) if status == "UNAVAILABLE" else None

    merchant_id = _merchant_id()
    com_retry(update_item_status, merchant_id, item_id, status)
    _registrar_mudanca_pausa(merchant_id, "ifood", "item", item_id, status, operador, nome, codigo_pdv, minutos=minutos, motivo=motivo)
    registrar_auditoria(
        operador,
        "pausar" if status == "UNAVAILABLE" else "despausar",
        item_id=item_id,
        nome=nome,
        codigo_pdv=codigo_pdv,
        detalhe=_descrever_pausa(motivo, minutos) if status == "UNAVAILABLE" else "",
    )
    return jsonify({"itemId": item_id, "status": status, "minutos": minutos})


@app.patch("/api/itens/<item_id>/preco")
@requer_login
def alterar_preco(item_id):
    dados = request.get_json(silent=True) or {}
    nome = str(dados.get("nome", "")).strip()
    preco_anterior = str(dados.get("preco_anterior", "")).strip()
    operador = g.usuario["nome"]
    try:
        preco = float(str(dados.get("preco", "")).replace(",", "."))
    except ValueError:
        raise ValueError("Preço inválido")
    if preco <= 0:
        raise ValueError("Preço deve ser maior que zero")

    merchant_id = _merchant_id()
    com_retry(update_item_price, merchant_id, item_id, preco)
    registrar_auditoria(
        operador,
        "alterar_preco",
        item_id=item_id,
        nome=nome,
        detalhe=f"novo preço: R$ {preco:.2f}",
        valor_de=preco_anterior,
        valor_para=f"R$ {preco:.2f}".replace(".", ","),
    )
    return jsonify({"itemId": item_id, "preco": preco})


@app.patch("/api/itens/<item_id>/codigo-pdv")
@requer_login
def alterar_codigo_pdv(item_id):
    dados = request.get_json(silent=True) or {}
    nome = str(dados.get("nome", "")).strip()
    codigo_anterior = str(dados.get("codigo_anterior", "")).strip()
    operador = g.usuario["nome"]
    codigo_pdv = str(dados.get("codigo_pdv", "")).strip()
    if not codigo_pdv:
        raise ValueError("Código PDV não pode ficar vazio")

    merchant_id = _merchant_id()
    com_retry(patch_item_external_code, merchant_id, item_id, codigo_pdv)
    registrar_auditoria(
        operador,
        "alterar_codigo_pdv",
        item_id=item_id,
        nome=nome,
        codigo_pdv=codigo_pdv,
        valor_de=codigo_anterior,
        valor_para=codigo_pdv,
    )
    return jsonify({"itemId": item_id, "codigo_pdv": codigo_pdv})


@app.patch("/api/itens/<item_id>/turnos")
@requer_login
def alterar_turnos(item_id):
    """Define em quais dias/horários um item fica disponível (ex: um prato que só vende
    no almoço). Pausado (`status=UNAVAILABLE`) sempre tem prioridade sobre o turno."""
    dados = request.get_json(silent=True) or {}
    nome = str(dados.get("nome", "")).strip()
    turnos = dados.get("turnos") or []
    operador = g.usuario["nome"]

    if not isinstance(turnos, list) or not turnos:
        raise ValueError("Informe ao menos um turno")
    dias = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    for turno in turnos:
        if not turno.get("startTime") or not turno.get("endTime"):
            raise ValueError("Cada turno precisa de startTime e endTime (formato HH:MM)")
        if not any(turno.get(dia) for dia in dias):
            raise ValueError("Cada turno precisa marcar ao menos um dia da semana")

    merchant_id = _merchant_id()
    com_retry(update_item_shifts, merchant_id, item_id, turnos)
    registrar_auditoria(operador, "definir_turnos_item", item_id=item_id, nome=nome, detalhe=f"{len(turnos)} turno(s)")
    return jsonify({"itemId": item_id, "turnos": turnos})


@app.delete("/api/itens/<item_id>")
@requer_papel(*PAPEIS_QUE_PODEM_CRIAR_ITEM)
def excluir_item(item_id):
    dados = request.get_json(silent=True) or {}
    category_id = str(dados.get("categoryId", "")).strip()
    product_id = str(dados.get("productId", "")).strip()
    nome = str(dados.get("nome", "")).strip()
    if not category_id or not product_id:
        raise ValueError("categoryId e productId são obrigatórios pra excluir um item")

    merchant_id = _merchant_id()
    com_retry(delete_item, merchant_id, category_id, product_id)
    registrar_auditoria(g.usuario["nome"], "excluir_item", item_id=item_id, nome=nome)
    return jsonify({"ok": True})


@app.post("/api/itens/pausar-em-massa")
@requer_login
def pausar_em_massa():
    """Pausa ou despausa vários itens de uma vez, item por item (a API do iFood não tem
    endpoint de status em lote), respeitando uma pausa entre chamadas por causa do rate limit.
    Uma falha em um item não interrompe os outros."""
    dados = request.get_json(silent=True) or {}
    alvos = dados.get("alvos") or []
    status = dados.get("status")
    operador = g.usuario["nome"]

    if status not in ("AVAILABLE", "UNAVAILABLE"):
        raise ValueError("status deve ser AVAILABLE ou UNAVAILABLE")
    if not isinstance(alvos, list) or not alvos:
        raise ValueError("Informe ao menos um item em alvos")
    minutos = _prazo_pausa(dados) if status == "UNAVAILABLE" else None
    motivo = str(dados.get("motivo", "")).strip()[:MOTIVO_MAX]
    detalhe = _descrever_pausa(motivo, minutos) if status == "UNAVAILABLE" else ""

    merchant_id = _merchant_id()
    acao = "pausar_em_massa" if status == "UNAVAILABLE" else "despausar_em_massa"
    resultados = []
    for i, alvo in enumerate(alvos):
        item_id = str(alvo.get("item_id", "")).strip()
        nome = str(alvo.get("nome", "")).strip()
        codigo_pdv = str(alvo.get("codigo_pdv", "")).strip()
        if not item_id:
            continue
        try:
            com_retry(update_item_status, merchant_id, item_id, status)
            _registrar_mudanca_pausa(merchant_id, "ifood", "item", item_id, status, operador, nome, codigo_pdv, minutos=minutos, motivo=motivo)
            registrar_auditoria(operador, acao, item_id=item_id, nome=nome, codigo_pdv=codigo_pdv, detalhe=detalhe)
            resultados.append({"itemId": item_id, "ok": True})
        except Exception as exc:  # segue processando o resto mesmo se um item falhar
            logger.error("Falha em %s para o item %s: %s", acao, item_id, exc)
            registrar_auditoria(operador, f"{acao}_erro", item_id=item_id, nome=nome, detalhe=str(exc))
            resultados.append({"itemId": item_id, "ok": False, "erro": str(exc)})
        if i < len(alvos) - 1:
            time.sleep(PAUSA_ENTRE_CHAMADAS)

    ok = sum(1 for r in resultados if r["ok"])
    return jsonify({"total": len(resultados), "ok": ok, "erro": len(resultados) - ok, "resultados": resultados})


@app.get("/api/auditoria")
@requer_login
def get_auditoria():
    limite = min(int(request.args.get("limite", 50)), 500)
    if not SUPABASE_CONFIGURADO:
        return jsonify([])

    # Filtra por loja (o front manda ?loja=<merchant_id>), pra o dashboard não misturar
    # o histórico de lojas/plataformas diferentes. Sem loja, traz tudo o que o usuário acessa.
    loja = request.args.get("loja")
    params = {"select": "*", "order": "criado_em.desc", "limit": limite}
    if loja:
        params["merchant_id"] = f"eq.{loja}"
    elif not g.usuario["super_admin"]:
        if not g.usuario["acessos"]:
            return jsonify([])
        params["merchant_id"] = _filtro_in(g.usuario["acessos"])

    try:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/auditoria",
            headers=_supabase_headers(),
            params=params,
            timeout=10,
        )
        resp.raise_for_status()
    except requests.exceptions.RequestException as exc:
        logger.error("Falha ao consultar auditoria no Supabase: %s", exc)
        return jsonify([])

    linhas = [
        {
            "timestamp": row.get("criado_em"),
            "operador": row.get("operador"),
            "acao": row.get("acao"),
            "item_id": row.get("item_id"),
            "codigo_pdv": row.get("codigo_pdv"),
            "nome": row.get("nome"),
            "detalhe": row.get("detalhe"),
            "valor_de": row.get("valor_de"),
            "valor_para": row.get("valor_para"),
        }
        for row in resp.json()
    ]
    return jsonify(linhas)


# Usuários, clientes e acessos no painel: só super admin. A lista de usuários mostra todo mundo
# (com os clientes e quantas lojas cada um acessa); convite e troca de papel em massa valem pras
# lojas do cliente da loja ativa; o acesso fino loja a loja é PUT /api/usuarios/<id>/acessos (ou
# scripts/gerenciar.py).

def _lojas_do_cliente(cliente_id):
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/lojas",
        headers=_supabase_headers(),
        params={"select": "id,merchant_id,nome", "cliente_id": f"eq.{cliente_id}"},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


@app.get("/api/usuarios")
@requer_super_admin
def listar_usuarios():
    resp_perfis = requests.get(
        f"{SUPABASE_URL}/rest/v1/perfis",
        headers=_supabase_headers(),
        params={"select": "id,email,nome,criado_em,senha_temporaria,super_admin", "order": "criado_em.asc"},
        timeout=10,
    )
    resp_perfis.raise_for_status()
    resp_acessos = requests.get(
        f"{SUPABASE_URL}/rest/v1/acessos",
        headers=_supabase_headers(),
        params={"select": "usuario_id,papel,lojas(merchant_id,cliente:clientes(nome))", "limit": 10000},
        timeout=10,
    )
    resp_acessos.raise_for_status()
    papeis, clientes = {}, {}
    for a in resp_acessos.json():
        if not a.get("lojas"):
            continue
        papeis.setdefault(a["usuario_id"], {})[a["lojas"]["merchant_id"]] = a["papel"]
        clientes.setdefault(a["usuario_id"], set()).add((a["lojas"].get("cliente") or {}).get("nome") or "?")
    loja_ativa = _loja_da_requisicao()
    usuarios = []
    for p in resp_perfis.json():
        meus = papeis.get(p["id"], {})
        # Papel mostrado: o da loja ativa; sem acesso nela, o maior que a pessoa tem.
        papel = meus.get(loja_ativa) or max(meus.values(), key=ORDEM_PAPEIS.get, default=None)
        usuarios.append({**p, "papel": papel, "lojas": len(meus), "clientes": sorted(clientes.get(p["id"], ()))})
    return jsonify(usuarios)


@app.get("/api/usuarios/<usuario_id>/acessos")
@requer_super_admin
def get_acessos_usuario(usuario_id):
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/acessos",
        headers=_supabase_headers(),
        params={"select": "loja_id,papel", "usuario_id": f"eq.{usuario_id}"},
        timeout=10,
    )
    resp.raise_for_status()
    return jsonify(resp.json())


@app.put("/api/usuarios/<usuario_id>/acessos")
@requer_super_admin
def definir_acessos_usuario(usuario_id):
    """Substitui os acessos da pessoa: {acessos: [{loja_id, papel}]}. Loja fora da lista = sem
    acesso. Grava primeiro (upsert) e só depois apaga as que saíram, pra uma falha no meio nunca
    deixar a pessoa sem acesso nenhum."""
    dados = request.get_json(silent=True) or {}
    nome = str(dados.get("nome", "")).strip()
    acessos = dados.get("acessos")
    if not isinstance(acessos, list):
        raise ValueError("Envie a lista de acessos.")
    linhas = {}
    for a in acessos:
        loja_id, papel = str((a or {}).get("loja_id") or "").strip(), str((a or {}).get("papel") or "").strip().lower()
        if not loja_id or papel not in PAPEIS_VALIDOS:
            raise ValueError("Acesso inválido: cada item precisa de loja_id e papel.")
        linhas[loja_id] = papel

    if linhas:
        resp = requests.post(
            f"{SUPABASE_URL}/rest/v1/acessos",
            headers={**_supabase_headers(), "Prefer": "resolution=merge-duplicates"},
            json=[{"usuario_id": usuario_id, "loja_id": l, "papel": p} for l, p in linhas.items()],
            timeout=10,
        )
        resp.raise_for_status()
    params = {"usuario_id": f"eq.{usuario_id}"}
    if linhas:
        params["loja_id"] = "not." + _filtro_in(linhas)
    resp = requests.delete(f"{SUPABASE_URL}/rest/v1/acessos", headers=_supabase_headers(), params=params, timeout=10)
    resp.raise_for_status()
    registrar_auditoria(g.usuario["nome"], "definir_acessos_usuario", item_id=usuario_id, nome=nome, detalhe=f"{len(linhas)} loja(s)")
    return jsonify({"id": usuario_id, "lojas": len(linhas)})


@app.get("/api/clientes")
@requer_super_admin
def listar_clientes():
    """Clientes (empresas) com as lojas de cada um."""
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/clientes",
        headers=_supabase_headers(),
        params={"select": "id,nome,slug,criado_em", "order": "criado_em.asc"},
        timeout=10,
    )
    resp.raise_for_status()
    lojas = _todas_lojas()
    return jsonify([
        {**c, "lojas": [{k: l.get(k) for k in ("id", "nome", "merchant_id", "plataforma")} for l in lojas if l.get("cliente_id") == c["id"]]}
        for c in resp.json()
    ])


@app.post("/api/clientes")
@requer_super_admin
def criar_cliente():
    dados = request.get_json(silent=True) or {}
    nome = str(dados.get("nome", "")).strip()
    slug = str(dados.get("slug", "")).strip().lower() or re.sub(r"[^a-z0-9]+", "-", nome.lower()).strip("-")
    if not nome or len(nome) > 60:
        raise ValueError("Informe o nome do cliente (até 60 caracteres).")
    if not re.fullmatch(r"[a-z0-9-]{2,40}", slug):
        raise ValueError("O identificador do link deve ter só letras minúsculas, números e hífen (sem acento).")
    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/clientes",
        headers={**_supabase_headers(), "Prefer": "return=representation"},
        json={"nome": nome, "slug": slug, "marca_nome": nome},
        timeout=10,
    )
    if resp.status_code == 409:
        raise ValueError(f"Já existe um cliente com o identificador '{slug}'.")
    resp.raise_for_status()
    registrar_auditoria(g.usuario["nome"], "criar_cliente", nome=nome, detalhe=slug)
    return jsonify({**resp.json()[0], "lojas": []}), 201


@app.patch("/api/lojas/<loja_id>/cliente")
@requer_super_admin
def mover_loja_de_cliente(loja_id):
    """Passa a loja pra outro cliente. Os acessos das pessoas a ela continuam — revise em Usuários."""
    dados = request.get_json(silent=True) or {}
    cliente_id = str(dados.get("cliente_id", "")).strip()
    if not cliente_id:
        raise ValueError("Escolha o cliente de destino.")
    resp = requests.patch(
        f"{SUPABASE_URL}/rest/v1/lojas",
        headers={**_supabase_headers(), "Prefer": "return=representation"},
        params={"id": f"eq.{loja_id}"},
        json={"cliente_id": cliente_id},
        timeout=10,
    )
    resp.raise_for_status()
    if not resp.json():
        raise ValueError("Loja não encontrada.")
    loja = resp.json()[0]
    registrar_auditoria(g.usuario["nome"], "mover_loja_cliente", item_id=loja_id, nome=loja.get("nome") or "", merchant_id=loja.get("merchant_id"))
    return jsonify(loja)


def _gerar_senha_aleatoria():
    alfabeto = string.ascii_letters + string.digits
    return "".join(secrets.choice(alfabeto) for _ in range(14))


def _marcar_senha_temporaria(usuario_id, valor):
    """Liga/desliga a flag que força troca de senha no próximo login. Chamado com True sempre
    que um administrador define a senha de alguém (criação ou reset); o próprio usuário desliga
    (False) ao trocar a senha dele mesmo, via POST /api/eu/senha-trocada."""
    resp = requests.patch(
        f"{SUPABASE_URL}/rest/v1/perfis",
        headers=_supabase_headers(),
        params={"id": f"eq.{usuario_id}"},
        json={"senha_temporaria": valor},
        timeout=10,
    )
    resp.raise_for_status()


def _dar_acesso(usuario_id, lojas, papel):
    """Upsert de `acessos`: o usuário passa a ter `papel` em cada uma dessas lojas."""
    if not lojas:
        return
    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/acessos",
        headers={**_supabase_headers(), "Prefer": "resolution=merge-duplicates"},
        json=[{"usuario_id": usuario_id, "loja_id": l["id"], "papel": papel} for l in lojas],
        timeout=10,
    )
    resp.raise_for_status()


@app.post("/api/usuarios/convidar")
@requer_super_admin
def convidar_usuario():
    """Cria a conta do usuário direto pela Admin API do Supabase, já com senha definida, e
    devolve essa senha pro administrador repassar por fora (WhatsApp, presencial, etc).

    Antes isso mandava um e-mail de convite (Supabase `/auth/v1/invite`) com um link mágico —
    só que esse link depende do e-mail chegar E de ninguém "clicar" nele antes da pessoa
    (scanner de segurança de e-mail corporativo costuma pré-visitar links e queima o token de
    um só uso). Criar a conta com senha já definida não depende de e-mail nenhum — sempre
    funciona, e o administrador já sabe a senha na hora, sem precisar torcer pro e-mail chegar.
    O perfil (nome + papel) é criado sozinho pelo trigger no banco (sql/002_*). A pessoa ganha
    `papel` em todas as lojas do cliente da loja ativa."""
    dados = request.get_json(silent=True) or {}
    email = str(dados.get("email", "")).strip().lower()
    nome = str(dados.get("nome", "")).strip()
    papel = str(dados.get("papel", "")).strip().lower()

    if not email or not nome:
        raise ValueError("Informe nome e e-mail.")
    if papel not in PAPEIS_VALIDOS:
        raise ValueError("Papel inválido.")
    lojas_cliente = _lojas_do_cliente(_cliente_da_loja(_merchant_id()))

    senha_nova = _gerar_senha_aleatoria()
    resp = requests.post(
        f"{SUPABASE_URL}/auth/v1/admin/users",
        headers=_supabase_headers(),
        json={
            "email": email,
            "password": senha_nova,
            "email_confirm": True,
            "user_metadata": {"nome": nome, "papel": papel},
        },
        timeout=15,
    )
    resp.raise_for_status()
    novo_id = resp.json().get("id")
    if novo_id:
        _marcar_senha_temporaria(novo_id, True)
        _dar_acesso(novo_id, lojas_cliente, papel)
    registrar_auditoria(g.usuario["nome"], "convidar_usuario", nome=nome, detalhe=f"{email} como {papel} em {len(lojas_cliente)} loja(s)")
    return jsonify({"email": email, "nome": nome, "senha": senha_nova}), 201


@app.post("/api/usuarios/<usuario_id>/resetar-senha")
@requer_super_admin
def resetar_senha_usuario(usuario_id):
    """Define uma senha nova pra alguém direto pela Admin API do Supabase e devolve ela pro
    administrador repassar por fora (WhatsApp, presencial, etc). Se o corpo do pedido trouxer
    uma `senha` específica, usa ela (validada com pelo menos 6 caracteres); senão gera uma
    aleatória — mesma ideia do `convidar_usuario` acima, mas pra quem já tem conta."""
    dados = request.get_json(silent=True) or {}
    senha_escolhida = str(dados.get("senha", "")).strip()
    nome = str(dados.get("nome", "")).strip()
    if senha_escolhida and len(senha_escolhida) < 6:
        raise ValueError("A senha precisa ter pelo menos 6 caracteres.")
    senha_nova = senha_escolhida or _gerar_senha_aleatoria()

    resp = requests.put(
        f"{SUPABASE_URL}/auth/v1/admin/users/{usuario_id}",
        headers=_supabase_headers(),
        json={"password": senha_nova, "email_confirm": True},
        timeout=15,
    )
    resp.raise_for_status()
    _marcar_senha_temporaria(usuario_id, True)
    registrar_auditoria(g.usuario["nome"], "resetar_senha_usuario", item_id=usuario_id, nome=nome)
    return jsonify({"id": usuario_id, "senha": senha_nova})


@app.post("/api/eu/senha-trocada")
@requer_login
def senha_trocada():
    """Chamado pelo front logo depois que o próprio usuário troca a senha (direto no Supabase,
    com o token dele) — desliga a flag que força a troca no próximo login."""
    _marcar_senha_temporaria(g.usuario["id"], False)
    return jsonify({"ok": True})


@app.patch("/api/usuarios/<usuario_id>/papel")
@requer_super_admin
def alterar_papel_usuario(usuario_id):
    """Troca o papel em todas as lojas do cliente da loja ativa a que a pessoa JÁ tem acesso
    (não dá acesso a loja nova — isso é pela CLI)."""
    dados = request.get_json(silent=True) or {}
    papel = str(dados.get("papel", "")).strip().lower()
    nome = str(dados.get("nome", "")).strip()
    if papel not in PAPEIS_VALIDOS:
        raise ValueError("Papel inválido.")
    lojas_cliente = _lojas_do_cliente(_cliente_da_loja(_merchant_id()))
    if not lojas_cliente:
        raise ValueError("Este cliente não tem lojas.")

    resp = requests.patch(
        f"{SUPABASE_URL}/rest/v1/acessos",
        headers=_supabase_headers(),
        params={"usuario_id": f"eq.{usuario_id}", "loja_id": _filtro_in(l["id"] for l in lojas_cliente)},
        json={"papel": papel},
        timeout=10,
    )
    resp.raise_for_status()
    registrar_auditoria(
        g.usuario["nome"], "alterar_papel_usuario", item_id=usuario_id, nome=nome, detalhe=f"novo papel: {papel}"
    )
    return jsonify({"id": usuario_id, "papel": papel})


def _agora_iso():
    return datetime.now(timezone.utc).isoformat()


STATUS_VALIDOS_PEDIDO = ("NOVO", "CONFIRMADO", "DESPACHADO", "CONCLUIDO", "CANCELADO")
STATUS_POR_CODIGO_EVENTO = {
    "CONFIRMED": "CONFIRMADO",
    "DISPATCHED": "DESPACHADO",
    "READY_TO_PICKUP": "DESPACHADO",
    "CONCLUDED": "CONCLUIDO",
    "CANCELLED": "CANCELADO",
}


def _acao_ifood_para_status(novo_status, tipo):
    """Qual chamada da Order API corresponde a mover o pedido pra `novo_status`. "Despachar"
    depende do tipo: entrega → dispatch; retirada/mesa → readyToPickup (o iFood recusa dispatch
    em pedido TAKEOUT). CONCLUIDO não tem chamada: quem conclui é o próprio iFood (evento
    CONCLUDED)."""
    if novo_status == "CONFIRMADO":
        return confirm_order
    if novo_status == "DESPACHADO":
        return dispatch_order if tipo == "ENTREGA" else ready_to_pickup
    return None


def _id_real_99(ifood_order_id):
    """Pedido real do 99 tem id numérico depois do prefixo "99-". Pedido de teste gerado pelo
    painel ("99-TESTE...") só existe no nosso banco."""
    ident = str(ifood_order_id or "")
    if not ident.startswith("99-"):
        return None
    resto = ident[3:]
    return int(resto) if resto.isdigit() else None


def _empurrar_status_99(app_shop_id, order_id_99, novo_status, motivo_codigo, motivo):
    if not (food99 and FOOD99_CONFIGURADO):
        raise ErroPedidoRecusado("99Food não configurado no servidor (FOOD99_APP_ID/FOOD99_APP_SECRET).")
    try:
        if novo_status == "CONFIRMADO":
            food99.confirm_order(app_shop_id, order_id_99)
        elif novo_status == "DESPACHADO":
            food99.order_ready(app_shop_id, order_id_99)
        elif novo_status == "CANCELADO":
            codigo = int(motivo_codigo) if str(motivo_codigo or "").isdigit() else 1080
            food99.cancel_order(app_shop_id, order_id_99, reason_id=codigo, reason=motivo or "")
    except Exception as exc:
        raise ErroPedidoRecusado(f"O 99Food não aceitou mudar este pedido para {novo_status}.", detalhe=str(exc)) from exc


def _preco_item(item):
    preco = item.get("unitPrice", item.get("price"))
    return preco.get("value") if isinstance(preco, dict) else preco


# Um pedido de verdade do iFood tem `ifood_order_id` no formato UUID. Pedido semeado pra
# demonstração ("DEMO-0001"), pedido de teste do 99Food ("99-...") e qualquer outro id fora
# desse formato só existem no NOSSO banco — empurrar mudança de status desses pra Order API
# do iFood devolve 404/422, o backend virava 4xx e o KDS desfazia o movimento na cara do
# usuário ("troco o pedido de lugar e ele volta sozinho").
_RE_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _pedido_e_local(ifood_order_id) -> bool:
    """True quando o pedido não existe do lado do iFood e a mudança de status é só local."""
    ident = str(ifood_order_id or "").strip()
    return not bool(_RE_UUID.match(ident))


def _atualizar_status_pedido(pedido_id, ifood_order_id, novo_status, operador, tipo="ENTREGA",
                             merchant_id=None, motivo_codigo=None, motivo=None):
    """Empurra a mudança de status pra plataforma certa e reflete localmente. CONCLUIDO não
    chama o iFood: pedidos são concluídos pelo próprio iFood (chega um evento CONCLUDED).
    Cancelamento no iFood exige `motivo_codigo` vindo de GET /cancellationReasons do pedido."""
    eh_99 = str(ifood_order_id or "").startswith("99-")
    id_99 = _id_real_99(ifood_order_id)
    aviso = None
    if id_99 is not None:
        try:
            _empurrar_status_99(merchant_id, id_99, novo_status, motivo_codigo, motivo)
        except ErroPedidoRecusado as exc:
            detalhe_99 = str(getattr(exc, "detalhe", "") or exc)
            if "12010" in detalhe_99 and novo_status != "CANCELADO":
                # [12010] = o pedido já está cancelado no 99 (ex: teste não confirmado em 5 min).
                # Alinha o painel com a realidade em vez de deixar o card "NOVO" pra sempre.
                requests.patch(
                    f"{SUPABASE_URL}/rest/v1/pedidos",
                    headers=_supabase_headers(),
                    params={"id": f"eq.{pedido_id}"},
                    json={"status": "CANCELADO", "atualizado_em": _agora_iso()},
                    timeout=10,
                )
                raise ErroPedidoRecusado(
                    "Este pedido já foi cancelado pelo 99Food (normalmente por não ter sido confirmado "
                    "a tempo). O status no painel foi atualizado para CANCELADO.",
                    detalhe=getattr(exc, "detalhe", None),
                ) from exc
            if novo_status != "DESPACHADO":
                raise
            # "Pronto" no 99 (order/ready) é só um AVISO pra otimizar a entrega (doc oficial) —
            # não muda o status do pedido (quem avança 400/500/600 é o próprio 99, pelo
            # entregador) e a loja de teste não aceita (teste cobre só confirmar/cancelar).
            # Recusa aqui não pode travar a cozinha: move no painel e devolve o motivo como aviso.
            logger.warning("99Food recusou order/ready de %s: %s", id_99, detalhe_99)
            aviso = (
                f"O 99Food não recebeu o aviso de pedido pronto ({detalhe_99}). "
                "O pedido foi movido no painel; a entrega segue pelo 99."
            )
    # Pedido de demonstração/teste não existe em plataforma nenhuma — só muda local.
    somente_local = _pedido_e_local(ifood_order_id) and id_99 is None
    if not eh_99 and not somente_local:
        try:
            if novo_status == "CANCELADO":
                if not motivo_codigo:
                    raise ValueError("Escolha o motivo do cancelamento (lista vem do iFood pra este pedido).")
                com_retry(cancel_order, ifood_order_id, str(motivo_codigo), motivo or "Cancelado pelo estabelecimento")
            else:
                acao = _acao_ifood_para_status(novo_status, tipo)
                if acao:
                    com_retry(acao, ifood_order_id)
        except requests.exceptions.HTTPError as exc:
            # O iFood recusou (pedido velho, já concluído do lado dele, fora da janela de
            # confirmação...). Não adianta gravar local e fingir que foi: o quadro ficaria
            # mentindo. Devolve 409 com o motivo REAL, em vez do erro genérico de API remota.
            corpo = exc.response.text if exc.response is not None else str(exc)
            codigo = exc.response.status_code if exc.response is not None else "?"
            logger.warning("iFood recusou %s -> %s (%s): %s", ifood_order_id, novo_status, codigo, corpo)
            raise ErroPedidoRecusado(
                f"O iFood não aceitou mudar este pedido para {novo_status} (HTTP {codigo}). "
                "Normalmente é pedido antigo demais, já finalizado do lado deles, ou fora da "
                "janela de confirmação.",
                detalhe=corpo,
            ) from exc

    # Acrescenta na linha do tempo (detalhes_brutos.timeline) — precisa reler pra não perder o resto.
    atual = requests.get(
        f"{SUPABASE_URL}/rest/v1/pedidos",
        headers=_supabase_headers(),
        params={"select": "detalhes_brutos", "id": f"eq.{pedido_id}"},
        timeout=10,
    )
    db = (atual.json()[0].get("detalhes_brutos") if atual.ok and atual.json() else None) or {}
    if not isinstance(db, dict):
        db = {}
    timeline = list(db.get("timeline") or [])
    timeline.append({"status": novo_status, "em": _agora_iso()})
    db["timeline"] = timeline
    if novo_status == "CANCELADO" and motivo:
        db["motivo_cancelamento"] = {"codigo": motivo_codigo, "descricao": motivo}

    resp = requests.patch(
        f"{SUPABASE_URL}/rest/v1/pedidos",
        headers={**_supabase_headers(), "Prefer": "return=representation"},
        params={"id": f"eq.{pedido_id}"},
        json={"status": novo_status, "atualizado_em": _agora_iso(), "detalhes_brutos": db},
        timeout=10,
    )
    resp.raise_for_status()
    origem = " (99Food)" if id_99 is not None else (" (só local)" if somente_local or eh_99 else "")
    sufixo_motivo = f" — motivo: {motivo}" if novo_status == "CANCELADO" and motivo else ""
    sufixo_aviso = " — 99Food não recebeu o aviso de pronto" if aviso else ""
    registrar_auditoria(
        operador, "alterar_status_pedido", item_id=pedido_id,
        detalhe=f"novo status: {novo_status}{origem}{sufixo_motivo}{sufixo_aviso}",
    )
    linha = resp.json()[0]
    return {**linha, "aviso": aviso} if aviso else linha


def _criar_pedido_local(merchant_id, order_id) -> bool:
    """Busca os detalhes completos do pedido na Order API e materializa localmente em
    `pedidos`/`itens_pedido` — idempotente (não duplica se `ifood_order_id` já existir)."""
    resp_existente = requests.get(
        f"{SUPABASE_URL}/rest/v1/pedidos",
        headers=_supabase_headers(),
        params={"select": "id", "ifood_order_id": f"eq.{order_id}"},
        timeout=10,
    )
    resp_existente.raise_for_status()
    if resp_existente.json():
        return False

    detalhes = com_retry(get_order_details, order_id)
    tipo = TIPO_IFOOD_PARA_INTERNO.get(detalhes.get("orderType"), "ENTREGA")
    # O iFood manda total.orderAmount como número direto (ex: 27.0); alguns esquemas antigos
    # usavam {value: X}. Trata os dois.
    _order_amount = (detalhes.get("total") or {}).get("orderAmount")
    total = _order_amount.get("value") if isinstance(_order_amount, dict) else _order_amount
    metodos = ((detalhes.get("payments") or {}).get("methods")) or []
    pagamento = ", ".join(m.get("method", "") for m in metodos if m.get("method")) or None

    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/pedidos",
        headers={**_supabase_headers(), "Prefer": "return=representation"},
        json={
            "ifood_order_id": order_id,
            "merchant_id": merchant_id,
            "status": "NOVO",
            "tipo": tipo,
            "pagamento": pagamento,
            "cliente": detalhes.get("customer"),
            "total": total,
            "detalhes_brutos": detalhes,
        },
        timeout=10,
    )
    resp.raise_for_status()
    pedido_criado = resp.json()[0]

    itens = [
        {
            "pedido_id": pedido_criado["id"],
            "nome": item.get("name"),
            "quantidade": item.get("quantity", 1),
            "preco": _preco_item(item),
            "observacao": item.get("observations"),
            "complementos": item.get("options"),
        }
        for item in detalhes.get("items", [])
    ]
    if itens:
        resp_itens = requests.post(f"{SUPABASE_URL}/rest/v1/itens_pedido", headers=_supabase_headers(), json=itens, timeout=10)
        resp_itens.raise_for_status()
    return True


def _registrar_e_materializar_evento(merchant_id, evento, origem, ack_enviado=False):
    """Processa UM evento de pedido do iFood — vindo do polling OU do webhook. Monta a linha de
    log, materializa pedido novo (PLACED) ou atualiza o status de um existente. Devolve
    (linha_de_log, entrou_pedido_novo)."""
    # O iFood manda o código curto em `code` ("PLC") e o completo em `fullCode` ("PLACED").
    # Nossas regras (PLACED/CONFIRMED/...) batem com o fullCode, então ele vem primeiro.
    codigo = evento.get("fullCode") or evento.get("code") or "DESCONHECIDO"
    order_id = evento.get("orderId")
    linha = {
        "merchant_id": merchant_id,
        "pedido_ifood_id": order_id,
        "tipo": CODIGO_EVENTO_LABEL.get(codigo, codigo),
        "origem": origem,
        "tratado": True,
        "ack_enviado": ack_enviado,
        "payload": evento,
    }
    novo = False
    if codigo == "PLACED" and order_id:
        novo = _criar_pedido_local(merchant_id, order_id)
    elif order_id and codigo in ("HANDSHAKE_DISPUTE", "HANDSHAKE_SETTLEMENT"):
        _registrar_disputa(order_id, codigo, evento)
    elif order_id and codigo in STATUS_POR_CODIGO_EVENTO:
        status_novo = STATUS_POR_CODIGO_EVENTO[codigo]
        requests.patch(
            f"{SUPABASE_URL}/rest/v1/pedidos",
            headers=_supabase_headers(),
            params={"ifood_order_id": f"eq.{order_id}"},
            json={"status": status_novo, "atualizado_em": _agora_iso()},
            timeout=10,
        )
        if status_novo == "CANCELADO":
            # Pedido cancelado encerra qualquer negociação pendente.
            _atualizar_detalhes_brutos(order_id, lambda db: db.pop("disputa", None))
    return linha, novo


def _atualizar_detalhes_brutos(ifood_order_id, mutar):
    """Lê `detalhes_brutos` do pedido, aplica `mutar(db)` e grava de volta."""
    atual = requests.get(
        f"{SUPABASE_URL}/rest/v1/pedidos",
        headers=_supabase_headers(),
        params={"select": "detalhes_brutos", "ifood_order_id": f"eq.{ifood_order_id}"},
        timeout=10,
    )
    atual.raise_for_status()
    linhas = atual.json()
    if not linhas:
        return False
    db = linhas[0].get("detalhes_brutos") or {}
    if not isinstance(db, dict):
        db = {}
    mutar(db)
    resp = requests.patch(
        f"{SUPABASE_URL}/rest/v1/pedidos",
        headers=_supabase_headers(),
        params={"ifood_order_id": f"eq.{ifood_order_id}"},
        json={"detalhes_brutos": db, "atualizado_em": _agora_iso()},
        timeout=10,
    )
    resp.raise_for_status()
    return True


def _registrar_disputa(order_id, codigo, evento):
    """HANDSHAKE_DISPUTE: o cliente pediu cancelamento/reembolso — guarda a negociação aberta
    em `detalhes_brutos.disputa` pra o KDS mostrar o alerta com Aceitar/Recusar.
    HANDSHAKE_SETTLEMENT: negociação encerrada (aceita, recusada ou expirada) — tira o alerta."""
    metadata = evento.get("metadata") or {}

    def mutar(db):
        if codigo == "HANDSHAKE_DISPUTE":
            db["disputa"] = {
                "id": metadata.get("disputeId") or metadata.get("id"),
                "acao": metadata.get("action"),
                "mensagem": metadata.get("message"),
                "acao_se_expirar": metadata.get("timeoutAction"),
                "expira_em": metadata.get("expiresAt"),
                "alternativas": metadata.get("alternatives") or [],
                "recebida_em": evento.get("createdAt") or _agora_iso(),
            }
        else:
            db.pop("disputa", None)
            db["ultima_negociacao"] = {"resultado": metadata, "em": evento.get("createdAt") or _agora_iso()}

    _atualizar_detalhes_brutos(order_id, mutar)


def _lojas_ifood():
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/lojas",
        headers=_supabase_headers(),
        params={"select": "*"},
        timeout=10,
    )
    resp.raise_for_status()
    return [l for l in resp.json() if (l.get("plataforma") or "ifood") == "ifood"]


def _eh_keepalive(linha_evento):
    payload = linha_evento.get("payload") or {}
    return str(payload.get("code") or payload.get("fullCode") or "").upper() == "KEEPALIVE"


def _processar_eventos(merchant_ids) -> int:
    """Um ciclo de polling pra uma ou mais lojas: busca eventos pendentes, materializa/atualiza
    pelos MESMOS helpers do webhook, grava o log em `eventos_ifood` e confirma (ack) no iFood.
    Confirma TODOS os eventos recebidos (regra do iFood — sem ack o evento volta pra sempre); o
    que falhou ao processar fica gravado com `tratado=false` pra investigar. Devolve quantos
    pedidos novos entraram."""
    eventos = com_retry(poll_events, merchant_ids)
    if not eventos:
        return 0

    padrao = merchant_ids if isinstance(merchant_ids, str) else merchant_ids[0]
    novos_pedidos = 0
    ids_para_confirmar = []
    linhas_evento = []
    ja_vistos = set()
    for evento in eventos:
        # O iFood pode devolver o mesmo evento duas vezes no mesmo lote — processa uma só.
        if evento["id"] in ja_vistos:
            continue
        ja_vistos.add(evento["id"])
        merchant_id = evento.get("merchantId") or padrao
        ids_para_confirmar.append(evento["id"])
        try:
            linha, novo = _registrar_e_materializar_evento(merchant_id, evento, "Consulta automática", ack_enviado=True)
        except Exception as exc:
            logger.warning("Falha ao processar evento %s (%s): %s", evento.get("id"), evento.get("fullCode"), exc)
            codigo = evento.get("fullCode") or evento.get("code") or "ERRO"
            linha, novo = {
                "merchant_id": merchant_id,
                "pedido_ifood_id": evento.get("orderId"),
                "tipo": CODIGO_EVENTO_LABEL.get(codigo, codigo),
                "origem": "Consulta automática",
                "tratado": False,
                "ack_enviado": True,
                "payload": evento,
            }, False
        linhas_evento.append(linha)
        if novo:
            novos_pedidos += 1

    # KEEPALIVE chega a cada polling e não diz nada — em 10/11/2026 eram quase todas as ~316 mil
    # linhas de `eventos_ifood`. Continua recebendo ACK (abaixo), só não é mais gravado.
    linhas_evento = [l for l in linhas_evento if not _eh_keepalive(l)]
    if linhas_evento:
        try:
            requests.post(f"{SUPABASE_URL}/rest/v1/eventos_ifood", headers=_supabase_headers(), json=linhas_evento, timeout=10)
        except requests.exceptions.RequestException as exc:
            logger.warning("Falha ao gravar log de eventos iFood: %s", exc)

    com_retry(acknowledge_events, ids_para_confirmar)
    return novos_pedidos


def _processar_eventos_da_loja(merchant_id) -> int:
    return _processar_eventos([merchant_id])


MONITOR_ID = "monitor"
MONITOR_TOLERANCIA_SEGUNDOS = 120


def _monitor_ativo():
    """True se o worker contínuo (worker/monitor.py) deu sinal de vida nos últimos 2 min."""
    try:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/monitor_heartbeat",
            headers=_supabase_headers(),
            params={"select": "ultimo_ping,info", "id": f"eq.{MONITOR_ID}"},
            timeout=10,
        )
        if not resp.ok or not resp.json():
            return False, None
        linha = resp.json()[0]
        ultimo = datetime.fromisoformat(linha["ultimo_ping"].replace("Z", "+00:00"))
        idade = (datetime.now(timezone.utc) - ultimo).total_seconds()
        return idade <= MONITOR_TOLERANCIA_SEGUNDOS, linha
    except Exception as exc:
        logger.warning("Não consegui ler o heartbeat do monitor: %s", exc)
        return False, None


@app.get("/api/pedidos")
@requer_login
def get_pedidos():
    merchant_id = _merchant_id()
    status = request.args.get("status")
    busca = (request.args.get("busca") or "").strip()
    params = {"select": "*", "merchant_id": f"eq.{merchant_id}", "order": "recebido_em.desc", "limit": 200}
    if status:
        params["status"] = f"eq.{status}"
    if busca:
        params["ifood_order_id"] = f"ilike.*{busca}*"

    resp = requests.get(f"{SUPABASE_URL}/rest/v1/pedidos", headers=_supabase_headers(), params=params, timeout=10)
    resp.raise_for_status()
    return jsonify(resp.json())


@app.get("/api/pedidos/<pedido_id>")
@requer_login
def get_pedido_detalhe(pedido_id):
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/pedidos",
        headers=_supabase_headers(),
        params={"select": "*", "id": f"eq.{pedido_id}"},
        timeout=10,
    )
    resp.raise_for_status()
    pedidos = resp.json()
    if not pedidos:
        return jsonify({"erro": "Pedido não encontrado."}), 404
    pedido = pedidos[0]
    _exigir_loja(pedido["merchant_id"])

    resp_itens = requests.get(
        f"{SUPABASE_URL}/rest/v1/itens_pedido",
        headers=_supabase_headers(),
        params={"select": "*", "pedido_id": f"eq.{pedido_id}"},
        timeout=10,
    )
    resp_itens.raise_for_status()
    pedido["itens"] = resp_itens.json()

    resp_eventos = requests.get(
        f"{SUPABASE_URL}/rest/v1/eventos_ifood",
        headers=_supabase_headers(),
        params={"select": "*", "pedido_ifood_id": f"eq.{pedido['ifood_order_id']}", "order": "recebido_em.asc"},
        timeout=10,
    )
    resp_eventos.raise_for_status()
    pedido["linha_do_tempo"] = resp_eventos.json()

    # Normaliza os itens RESPEITANDO a API de cada plataforma (sem misturar): cada uma guarda
    # o pedido no seu formato nativo em `detalhes_brutos`; a reconciliação pro shape que o KDS
    # espera ({nome, quantidade, preco, complementos:[{nome,grupo,preco}], obs}) acontece só aqui,
    # na leitura.
    db = pedido.get("detalhes_brutos") or {}
    eh_99 = str(pedido.get("ifood_order_id") or "").startswith("99-")
    if isinstance(db, dict):
        if eh_99:
            # 99Food: itens em detalhes_brutos.itens (nome/qtd/obs/complementos).
            if not pedido["itens"] and db.get("itens"):
                pedido["itens"] = [
                    {
                        "id": i,
                        "quantidade": it.get("qtd", 1),
                        "nome": it.get("nome"),
                        "codigo_pdv": it.get("codigo_pdv") or "",
                        "preco": it.get("preco"),
                        "complementos": it.get("complementos") or [],
                        "obs": it.get("obs") or "",
                    }
                    for i, it in enumerate(db["itens"])
                ]
        elif db.get("items"):
            # iFood: shape cru da Order API em detalhes_brutos.items (name/quantity/options).
            # É a fonte autoritativa — a tabela `itens_pedido` guarda os `options` crus e o preço
            # UNITÁRIO, que exibem errado no modal (complementos sem nome, total baixo). Por isso
            # normaliza a partir do bruto, não das colunas da tabela.
            def _num(v):
                return v.get("value") if isinstance(v, dict) else v
            pedido["itens"] = [
                {
                    "id": i,
                    "quantidade": it.get("quantity", 1),
                    "nome": it.get("name"),
                    "preco": _num(it.get("totalPrice") if it.get("totalPrice") is not None
                                  else (it.get("price") if it.get("price") is not None else it.get("unitPrice"))),
                    "complementos": [
                        {"nome": o.get("name"), "preco": _num(o.get("price")), "grupo": o.get("groupName") or ""}
                        for o in (it.get("options") or [])
                    ],
                    "obs": it.get("observations") or "",
                }
                for i, it in enumerate(db["items"])
            ]
        if not pedido["linha_do_tempo"] and db.get("timeline"):
            rot = {
                "NOVO": "Novo pedido recebido", "CONFIRMADO": "Pedido confirmado",
                "DESPACHADO": "Saiu para entrega / despachado", "CONCLUIDO": "Pedido concluído",
                "CANCELADO": "Pedido cancelado",
            }
            pedido["linha_do_tempo"] = [
                {"id": i, "tipo": rot.get(t.get("status"), t.get("status")), "recebido_em": t.get("em")}
                for i, t in enumerate(db["timeline"])
            ]
    return jsonify(pedido)


@app.post("/api/pedidos/<pedido_id>/status")
@requer_login
def alterar_status_pedido(pedido_id):
    dados = request.get_json(silent=True) or {}
    novo_status = str(dados.get("status", "")).strip().upper()
    if novo_status not in STATUS_VALIDOS_PEDIDO:
        raise ValueError("status inválido.")

    pedido = _buscar_pedido(pedido_id)
    if not pedido:
        return jsonify({"erro": "Pedido não encontrado."}), 404

    atualizado = _atualizar_status_pedido(
        pedido_id,
        pedido["ifood_order_id"],
        novo_status,
        g.usuario["nome"],
        tipo=pedido.get("tipo") or "ENTREGA",
        merchant_id=pedido.get("merchant_id"),
        motivo_codigo=str(dados.get("motivo_codigo") or "").strip() or None,
        motivo=str(dados.get("motivo") or "").strip() or None,
    )
    return jsonify(atualizado)


def _buscar_pedido(pedido_id):
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/pedidos",
        headers=_supabase_headers(),
        params={"select": "id,ifood_order_id,tipo,merchant_id,status,detalhes_brutos", "id": f"eq.{pedido_id}"},
        timeout=10,
    )
    resp.raise_for_status()
    pedidos = resp.json()
    if pedidos:
        _exigir_loja(pedidos[0]["merchant_id"])
    return pedidos[0] if pedidos else None


@app.get("/api/pedidos/<pedido_id>/motivos-cancelamento")
@requer_login
def get_motivos_cancelamento(pedido_id):
    """Motivos válidos pra cancelar ESTE pedido agora. iFood: vem da Order API (muda por
    pedido/momento). 99Food: lista fixa do swagger. Pedido de teste: lista genérica."""
    pedido = _buscar_pedido(pedido_id)
    if not pedido:
        return jsonify({"erro": "Pedido não encontrado."}), 404
    ident = pedido["ifood_order_id"]
    if str(ident).startswith("99-") and food99:
        motivos = [{"codigo": str(k), "descricao": v} for k, v in food99.MOTIVOS_CANCELAMENTO.items()]
    elif _pedido_e_local(ident):
        motivos = [{"codigo": "LOCAL", "descricao": "Cancelado pela loja (pedido de teste)"}]
    else:
        brutos = com_retry(get_cancellation_reasons, ident)
        motivos = [
            {"codigo": str(m.get("cancelCode") or m.get("code") or ""), "descricao": m.get("description") or ""}
            for m in brutos
        ]
    return jsonify(motivos)


def _disputa_do_pedido(pedido_id):
    pedido = _buscar_pedido(pedido_id)
    if not pedido:
        raise ValueError("Pedido não encontrado.")
    disputa = (pedido.get("detalhes_brutos") or {}).get("disputa") or {}
    if not disputa.get("id"):
        raise ValueError("Este pedido não tem negociação aberta.")
    return pedido, disputa


@app.post("/api/pedidos/<pedido_id>/disputa/aceitar")
@requer_login
def aceitar_disputa(pedido_id):
    """Aceita o pedido de cancelamento/reembolso do cliente (Plataforma de Negociação)."""
    pedido, disputa = _disputa_do_pedido(pedido_id)
    com_retry(accept_dispute, disputa["id"])
    _atualizar_detalhes_brutos(
        pedido["ifood_order_id"],
        lambda db: (db.pop("disputa", None), db.__setitem__("ultima_negociacao", {"resultado": "ACEITA", "em": _agora_iso()})),
    )
    registrar_auditoria(g.usuario["nome"], "aceitar_negociacao", item_id=pedido_id, detalhe=f"disputa {disputa['id']} ({disputa.get('acao')})")
    return jsonify({"ok": True})


@app.post("/api/pedidos/<pedido_id>/disputa/recusar")
@requer_login
def recusar_disputa(pedido_id):
    dados = request.get_json(silent=True) or {}
    motivo = str(dados.get("motivo", "")).strip()
    if not motivo:
        raise ValueError("Informe o motivo da recusa — o iFood exige.")
    pedido, disputa = _disputa_do_pedido(pedido_id)
    com_retry(reject_dispute, disputa["id"], motivo)
    _atualizar_detalhes_brutos(
        pedido["ifood_order_id"],
        lambda db: (db.pop("disputa", None), db.__setitem__("ultima_negociacao", {"resultado": "RECUSADA", "motivo": motivo, "em": _agora_iso()})),
    )
    registrar_auditoria(g.usuario["nome"], "recusar_negociacao", item_id=pedido_id, detalhe=f"disputa {disputa['id']} — {motivo}")
    return jsonify({"ok": True})


@app.post("/api/pedidos/<pedido_id>/ocultar")
@requer_login
def ocultar_pedido_kds(pedido_id):
    """"Limpar" no KDS: some do quadro sem apagar o pedido (continua em Pedidos/Auditoria)."""
    if not _buscar_pedido(pedido_id):
        return jsonify({"erro": "Pedido não encontrado."}), 404
    resp = requests.patch(
        f"{SUPABASE_URL}/rest/v1/pedidos",
        headers={**_supabase_headers(), "Prefer": "return=representation"},
        params={"id": f"eq.{pedido_id}"},
        json={"oculto_kds": True, "atualizado_em": _agora_iso()},
        timeout=10,
    )
    resp.raise_for_status()
    resultado = resp.json()
    if not resultado:
        return jsonify({"erro": "Pedido não encontrado."}), 404
    return jsonify(resultado[0])


@app.post("/api/pedidos/buscar")
@requer_login
def buscar_pedidos():
    """Consulta agora os eventos pendentes no iFood (Events API) pra loja informada. Chamado
    manualmente ("Atualizar do iFood") e automaticamente a cada ~15s pelas telas de Pedidos/KDS
    enquanto abertas. Não existe worker/cron nesse projeto (deploy é uma função serverless da
    Vercel, sem processo contínuo) — o polling só roda enquanto alguém está com a tela aberta,
    o que já cobre o uso real (a tela fica ligada na cozinha/balcão).
    Quando o worker contínuo (worker/monitor.py) está ativo, ELE é o dono do polling: aqui não
    consulta o iFood de novo (evita processar o mesmo evento em dois lugares) e só avisa a tela."""
    ativo, _ = _monitor_ativo()
    if ativo:
        return jsonify({"novosPedidos": 0, "monitorAtivo": True})
    merchant_id = _merchant_id()
    novos_pedidos = _processar_eventos_da_loja(merchant_id)
    return jsonify({"novosPedidos": novos_pedidos, "monitorAtivo": False})


@app.get("/api/eventos")
@requer_login
def get_eventos():
    merchant_id = _merchant_id()
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/eventos_ifood",
        headers=_supabase_headers(),
        params={"select": "*", "merchant_id": f"eq.{merchant_id}", "order": "recebido_em.desc", "limit": 200},
        timeout=10,
    )
    resp.raise_for_status()
    return jsonify(resp.json())


# ---- Webhook 99Food (DiDi) ----
# O 99Food não tem polling: ele faz POST aqui a cada evento (pedido novo, cancelamento,
# status de upload de cardápio). Rota PÚBLICA (sem @requer_login) — o 99 chama de fora.
# Registra o payload cru pra inspeção/automação e responde errno:0 (a confirmação que o
# 99 espera). Cadastre a URL pública desta rota no campo "Endereço do webhook" do portal.
EVENTOS_99_LOG = None if RODANDO_NO_VERCEL else (DATA_DIR / "eventos_99food.jsonl")


@app.get("/webhook/99food")
def webhook_99food_check():
    """Verificação/health que o portal do 99 pode fazer ao cadastrar o webhook."""
    return jsonify({"errno": 0, "errmsg": "ok"})


@app.post("/webhook/99food")
def webhook_99food():
    payload = request.get_json(silent=True)
    if payload is None:
        payload = request.get_data(as_text=True)
    logger.info("99Food webhook recebido: %s", payload)
    if EVENTOS_99_LOG is not None:
        try:
            with open(EVENTOS_99_LOG, "a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {"recebido_em": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "payload": payload},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        except Exception as exc:  # nunca deixa o log derrubar a resposta ao 99
            logger.warning("Falha ao gravar evento 99Food: %s", exc)
    # Materializa o pedido no KDS a partir do evento (best-effort — nunca derruba o 200 pro 99).
    try:
        _processar_evento_99(payload)
    except Exception as exc:
        logger.warning("Falha ao processar evento 99Food: %s", exc)
    return jsonify({"errno": 0, "errmsg": "ok"})


# O iFood também pode entregar eventos de PEDIDO por WEBHOOK (push) em vez de polling. Esta rota
# pública recebe o POST do iFood e materializa no KDS pelo MESMO pipeline do polling. No modo
# webhook o próprio 200 desta resposta É a confirmação (não se chama events/acknowledgment).
# Cadastre a URL pública desta rota no webhook da aplicação (Portal do Desenvolvedor iFood).
@app.get("/webhook/ifood")
def webhook_ifood_check():
    """Health check que o portal do iFood pode bater ao cadastrar/validar o webhook."""
    return jsonify({"status": "ok"})


def _assinatura_ifood_valida(corpo: bytes, assinatura: str) -> bool:
    """O iFood assina cada POST do webhook com HMAC-SHA256 do corpo CRU usando o clientSecret
    do app, em hexadecimal, no header X-IFood-Signature. Compara em tempo constante."""
    segredo = os.environ.get("IFOOD_CLIENT_SECRET", "")
    if not segredo or not assinatura:
        return False
    esperado = hmac.new(segredo.encode("utf-8"), corpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperado.lower(), assinatura.strip().lower())


# Desligar só pra depurar localmente (ex: simular POST com curl). Em produção, sempre ligado.
IFOOD_WEBHOOK_VALIDAR_ASSINATURA = os.environ.get("IFOOD_WEBHOOK_VALIDAR_ASSINATURA", "1") != "0"


@app.post("/webhook/ifood")
def webhook_ifood():
    corpo_cru = request.get_data(cache=True)
    if IFOOD_WEBHOOK_VALIDAR_ASSINATURA and not _assinatura_ifood_valida(
        corpo_cru, request.headers.get("X-IFood-Signature", "")
    ):
        # Sem assinatura válida qualquer um poderia injetar pedido falso no KDS.
        logger.warning("Webhook iFood recusado: assinatura ausente/inválida (ip=%s)", request.remote_addr)
        return jsonify({"erro": "assinatura inválida"}), 401
    payload = request.get_json(silent=True)
    logger.info("iFood webhook recebido: %s", payload)
    # O iFood pode mandar um evento único (dict), uma lista, ou {"events": [...]}.
    if isinstance(payload, list):
        eventos = payload
    elif isinstance(payload, dict):
        eventos = payload.get("events") if isinstance(payload.get("events"), list) else [payload]
    else:
        eventos = []

    linhas = []
    for evento in eventos:
        if not isinstance(evento, dict):
            continue
        merchant_id = evento.get("merchantId") or evento.get("merchant_id") or MERCHANT_ID_PADRAO
        try:
            linha, _ = _registrar_e_materializar_evento(merchant_id, evento, "Webhook iFood", ack_enviado=True)
        except Exception as exc:  # nunca vira 5xx: o iFood desativa o webhook se falhar em série
            logger.warning("Falha ao processar evento iFood: %s", exc)
            codigo = evento.get("fullCode") or evento.get("code") or "ERRO"
            linha = {
                "merchant_id": merchant_id,
                "pedido_ifood_id": evento.get("orderId"),
                "tipo": CODIGO_EVENTO_LABEL.get(codigo, codigo),
                "origem": "Webhook iFood",
                "tratado": False,
                "ack_enviado": True,
                "payload": evento,
            }
        linhas.append(linha)

    linhas = [l for l in linhas if not _eh_keepalive(l)]
    if linhas:
        try:
            requests.post(f"{SUPABASE_URL}/rest/v1/eventos_ifood", headers=_supabase_headers(), json=linhas, timeout=10)
        except Exception as exc:
            logger.warning("Falha ao gravar eventos iFood: %s", exc)

    # 200 sempre — no modo webhook o 2xx é o ack; erro interno não pode virar 5xx.
    return jsonify({"status": "ok", "processados": len(linhas)})


# 99 order_status -> status do KDS (aceita código numérico ou texto).
STATUS_99_KDS = {
    # Tabela oficial (developer.didi-food.com > Order API > Get Order Details > Order Status):
    # 100 criado · 200 aceito pela loja · 400 entregador pegou · 500 entregador chegou no cliente
    # · 600 finalizado · 9xx cancelado (901/902 cliente, 921/923 loja, 922 timeout de
    # confirmação, 961 atendimento, 971/981 entregador). 300/700/800 não existem na tabela.
    "100": "NOVO", "200": "CONFIRMADO", "300": "CONFIRMADO", "400": "DESPACHADO",
    "500": "DESPACHADO", "600": "CONCLUIDO", "700": "CONCLUIDO", "800": "CANCELADO",
    "900": "CANCELADO", "1000": "CANCELADO",
    # atalhos numéricos da simulação + textos
    "1": "NOVO", "2": "CONFIRMADO", "3": "DESPACHADO", "4": "CONCLUIDO", "5": "CANCELADO",
    "new": "NOVO", "placed": "NOVO", "confirmed": "CONFIRMADO", "preparing": "CONFIRMADO",
    "ready": "DESPACHADO", "dispatched": "DESPACHADO", "shipping": "DESPACHADO",
    "completed": "CONCLUIDO", "finished": "CONCLUIDO", "concluded": "CONCLUIDO",
    "cancelled": "CANCELADO", "canceled": "CANCELADO",
}


def _status_99_kds(st, oi):
    """Status do 99 → KDS. O 99 usa subcódigos dentro de cada faixa (ex: 922 = cancelado
    automaticamente por falta de confirmação), então código exato que não está no mapa cai pela
    FAIXA da centena, nunca direto em NOVO. `cancel_time` preenchido também é cancelamento."""
    if isinstance(oi, dict) and (oi.get("cancel_time") or 0) > 0:
        return "CANCELADO"
    chave = str(st).lower()
    if chave in STATUS_99_KDS:
        return STATUS_99_KDS[chave]
    if chave.isdigit() and int(chave) >= 100:
        n = int(chave)
        if n >= 800:
            return "CANCELADO"
        if n >= 600:
            return "CONCLUIDO"
        if n >= 400:
            return "DESPACHADO"
        if n >= 200:
            return "CONFIRMADO"
    return "NOVO"


# delivery_type do 99: 1 = entrega; 2/3 = retirada. + textos da simulação.
TIPO_99_KDS = {
    "1": "ENTREGA", "2": "RETIRADA", "3": "RETIRADA",
    "delivery": "ENTREGA", "pickup": "RETIRADA", "takeout": "RETIRADA", "self_pickup": "RETIRADA",
}
PAGAMENTO_99 = {"1": "Online (99)", "2": "Dinheiro", "0": "99Food", "None": "99Food"}


def _nome_cliente_99(addr, data):
    if isinstance(addr, dict):
        nome = addr.get("name") or (f"{addr.get('first_name', '')} {addr.get('last_name', '')}").strip()
        if nome:
            return nome
    ui = data.get("user_info")
    if isinstance(ui, dict) and ui.get("name"):
        return ui["name"]
    return data.get("customer_name") or "Cliente 99"


def _centavos(v):
    """O 99 manda todo preço em centavos (ex: 300 = R$3,00) → converte pra reais."""
    return round((v or 0) / 100.0, 2) if isinstance(v, (int, float)) else float(v or 0)


def _unix_iso(ts):
    return datetime.fromtimestamp(int(ts), timezone.utc).isoformat()


# Quem cancelou, pelo código de status do 99 (tabela oficial, ver STATUS_99_KDS): 901/902 cliente,
# 921/922/923 loja (922 = não confirmou a tempo), 961 atendimento, 971/981 entregador.
def _responsavel_cancelamento_99(st):
    codigo = str(st)
    if codigo.startswith("90"):
        return "cliente"
    if codigo.startswith("92"):
        return "loja"
    if codigo.startswith("96"):
        return "plataforma"
    if codigo.startswith(("97", "98")):
        return "entregador"
    return "desconhecido"


def _receita_99(price, promocoes=None):
    """Receita do pedido pra loja, em centavos, como na "Receita de vendas estimada" do portal do
    99: preço cheio dos itens − a parte dos descontos que a loja bancou − entrega cobrada da loja.
    O 99 de produção NÃO manda real_price/real_pay_price (usados só se vierem, ex. ambiente de
    teste). Conferido com o portal em 19/11/2026: 597 pedidos, R$ 31.045,51 contra R$ 31.174,59."""
    if price.get("real_pay_price") or price.get("real_price"):
        return price.get("real_pay_price") or price.get("real_price")
    subsidio_loja = sum((p or {}).get("shop_subside_price") or 0 for p in promocoes or [])
    return (price.get("order_price") or 0) - subsidio_loja - (price.get("store_charged_delivery_price") or 0)


def _codigo_pdv_99(it):
    """Código PDV de um item/complemento do pedido do 99: app_external_id, senão app_item_id.
    Item criado no portal sem código vem com app_item_id "0" — trata como vazio."""
    for campo in ("app_external_id", "app_item_id"):
        valor = str(it.get(campo) or "").strip()
        if valor and valor != "0":
            return valor
    return ""


def _mapear_pedido_99(app_shop_id, data):
    """Converte o payload de pedido do 99 numa linha da tabela `pedidos`.
    Aceita o formato REAL (evento orderNew: data.order_info.*) e o achatado (simulação)."""
    oi = data.get("order_info") if isinstance(data.get("order_info"), dict) else data
    order_id = str(oi.get("order_id") or data.get("order_id") or data.get("id") or "").strip()
    if not order_id:
        return None
    st = oi.get("status", data.get("order_status", data.get("status")))
    status = _status_99_kds(st, oi)
    dt = oi.get("delivery_type", data.get("order_type", data.get("type")))
    tipo = TIPO_99_KDS.get(str(dt).lower(), "RETIRADA" if str(dt) in ("2", "3") else "ENTREGA")
    price = oi.get("price") if isinstance(oi.get("price"), dict) else {}
    bruto = _receita_99(price, oi.get("promotions")) if price else (data.get("total_amount") or data.get("total") or 0)
    itens_src = oi.get("order_items") or data.get("items") or []
    itens = []
    for it in itens_src:
        # complementos/adicionais do item (o 99 manda em sub_item_list)
        subs = it.get("sub_item_list") or it.get("complements") or it.get("complementos") or []
        complementos = [
            {
                "nome": s.get("name") or s.get("nome"),
                "preco": _centavos(s.get("total_price") or s.get("price") or s.get("preco") or 0),
                "grupo": s.get("content_name") or s.get("grupo") or "",
                "codigo_pdv": _codigo_pdv_99(s),
            }
            for s in subs
            if (s.get("name") or s.get("nome"))
        ]
        itens.append(
            {
                "nome": it.get("name") or it.get("item_name"),
                "codigo_pdv": _codigo_pdv_99(it),
                "qtd": it.get("amount") or it.get("count") or 1,
                "preco": _centavos(it.get("total_price") or it.get("price") or 0),
                "obs": it.get("remark") or it.get("obs") or "",
                "complementos": complementos,
            }
        )
    oid = order_id if order_id.startswith("99-") else f"99-{order_id}"
    # Horários do 99 (unix) viram a linha do tempo real do pedido; sem eles (simulação), "agora".
    horarios = {k: oi.get(k) for k in ("create_time", "pay_time", "shop_confirm_time", "complete_time", "cancel_time") if oi.get(k)}
    timeline = [
        {"status": s_kds, "em": _unix_iso(horarios[campo])}
        for campo, s_kds in (("create_time", "NOVO"), ("shop_confirm_time", "CONFIRMADO"), ("complete_time", "CONCLUIDO"), ("cancel_time", "CANCELADO"))
        # cancelado: o 99 repete o cancel_time no complete_time — não é "concluído"
        if horarios.get(campo) and not (campo == "complete_time" and horarios.get("cancel_time"))
    ] or [{"status": status, "em": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())}]
    pedido = {
        "ifood_order_id": oid,
        "merchant_id": app_shop_id,
        "status": status,
        "tipo": tipo,
        "pagamento": PAGAMENTO_99.get(str(oi.get("pay_type", data.get("pay_type"))), "99Food"),
        "cliente": {"name": _nome_cliente_99(oi.get("receive_address"), data)},
        "total": _centavos(bruto),
        "oculto_kds": False,
        "detalhes_brutos": {
            "origem": "99Food (webhook)",
            "status_99": st,
            "status_anterior_99": oi.get("before_status"),
            # Bloco `price` do 99 como veio (centavos): itens, entrega, descontos, cupom, reembolso.
            # É dele que saem as métricas iguais às do portal do 99.
            "preco_99": price or None,
            # [{promo_type, promo_discount, shop_subside_price}] — quanto de cada desconto a loja bancou
            "promocoes_99": oi.get("promotions") or None,
            # custo da entrega pro 99 (centavos) — entra na "perda financeira" de cancelamento do portal
            "logistica_99": oi.get("logistics_cost"),
            "horarios_99": horarios,
            "itens": itens,
            "timeline": timeline,
        },
    }
    if status == "CANCELADO":
        pedido["detalhes_brutos"]["cancelamento"] = {"codigo": st, "responsavel": _responsavel_cancelamento_99(st)}
    if horarios.get("create_time"):
        pedido["recebido_em"] = _unix_iso(horarios["create_time"])
    return pedido


def _upsert_pedido_99(pedido):
    """Insere (pedido novo) ou atualiza (pedido existente) na tabela `pedidos`. Na atualização,
    junta o `detalhes_brutos` novo com o que já estava (o painel guarda coisas lá, ex. negociação)."""
    if not SUPABASE_CONFIGURADO:
        return
    oid = pedido["ifood_order_id"]
    agora = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    achar = requests.get(
        f"{SUPABASE_URL}/rest/v1/pedidos",
        headers=_supabase_headers(),
        params={"select": "id,detalhes_brutos", "ifood_order_id": f"eq.{oid}"},
        timeout=10,
    )
    achar.raise_for_status()
    existentes = achar.json()
    if existentes:
        antigo = existentes[0].get("detalhes_brutos") or {}
        resp = requests.patch(
            f"{SUPABASE_URL}/rest/v1/pedidos",
            headers=_supabase_headers(),
            params={"ifood_order_id": f"eq.{oid}"},
            json={
                "status": pedido["status"],
                "tipo": pedido["tipo"],
                "pagamento": pedido["pagamento"],
                "cliente": pedido["cliente"],
                "total": pedido["total"],
                "detalhes_brutos": {**(antigo if isinstance(antigo, dict) else {}), **pedido["detalhes_brutos"]},
                "atualizado_em": agora,
            },
            timeout=10,
        )
    else:
        resp = requests.post(f"{SUPABASE_URL}/rest/v1/pedidos", headers=_supabase_headers(), json=pedido, timeout=10)
    resp.raise_for_status()


def _registrar_evento_99(evento, app_shop_id, order_id):
    """Guarda o webhook cru do 99 em `eventos_ifood` (tabela de eventos de todas as plataformas),
    pra dar pra ver exatamente o que o 99 mandou — ex.: como chega um cancelamento. Best-effort."""
    if not (SUPABASE_CONFIGURADO and app_shop_id):
        return
    try:
        requests.post(
            f"{SUPABASE_URL}/rest/v1/eventos_ifood",
            headers=_supabase_headers(),
            json={
                "merchant_id": app_shop_id,
                "pedido_ifood_id": f"99-{order_id}" if order_id else None,
                "tipo": str(evento.get("type") or "?")[:60],
                "origem": "99Food (webhook)",
                "tratado": True,
                "payload": evento,
            },
            timeout=10,
        ).raise_for_status()
    except requests.exceptions.RequestException as exc:
        logger.warning("Não gravei o evento do 99 (%s): %s", evento.get("type"), exc)


def _processar_evento_99(evento):
    """Se o evento do webhook for de PEDIDO, materializa/atualiza no KDS. Ignora os demais
    (shopStatus, shopBindStatus, etc.)."""
    if not isinstance(evento, dict):
        return
    tipo_evt = str(evento.get("type", "")).lower()
    data = evento.get("data") or {}
    if not isinstance(data, dict):
        return
    app_shop_id = str(evento.get("app_shop_id") or data.get("app_shop_id") or "").strip()
    order_id = data.get("order_id") or data.get("id") or evento.get("order_id")
    if "order" not in tipo_evt and not order_id:
        return  # não é evento de pedido
    _registrar_evento_99(evento, app_shop_id, order_id)

    # Pedido real (id numérico): SEMPRE busca o detalhe completo na API — o webhook às vezes traz
    # só parte dos dados (sem o bloco `price`, sem o status final), e as métricas dependem dele.
    # Pedido de teste (id "TESTE...") ou detalhe indisponível: usa o que veio inline no evento.
    tem_inline = any(k in data for k in ("total_amount", "total", "user_info", "cliente", "order_status", "order_info"))
    if order_id and str(order_id).isdigit() and food99 and app_shop_id:
        try:
            det = food99.order_detail(app_shop_id, order_id)
            if isinstance(det, dict):
                data = {**data, **det}
        except Exception as exc:
            if not tem_inline:
                logger.warning("order_detail 99 falhou (%s) — sem dados pra materializar", exc)
                return
            logger.warning("order_detail 99 falhou (%s) — usando os dados do webhook", exc)
    elif not tem_inline:
        return

    pedido = _mapear_pedido_99(app_shop_id, data)
    if pedido:
        _upsert_pedido_99(pedido)
        logger.info("pedido 99 materializado no KDS: %s (%s)", pedido["ifood_order_id"], pedido["status"])


# Pedidos do 99 que não chegaram a um status final (o webhook de mudança nem sempre chega): o
# worker reconfere com a API, poucos por ciclo, os mais antigos primeiro.
STATUS_ABERTOS_KDS = ("NOVO", "CONFIRMADO", "DESPACHADO")


def sincronizar_pedidos_99_abertos(limite=20, horas=48):
    if not (food99 and FOOD99_CONFIGURADO and SUPABASE_CONFIGURADO):
        return 0
    desde = (datetime.now(timezone.utc) - timedelta(hours=horas)).isoformat()
    ate = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/pedidos",
        headers=_supabase_headers(),
        params={
            "select": "ifood_order_id,merchant_id",
            "ifood_order_id": "like.99-*",
            "status": _filtro_in(STATUS_ABERTOS_KDS),
            "and": f"(recebido_em.gte.{desde},atualizado_em.lt.{ate})",
            "order": "atualizado_em.asc",
            "limit": limite,
        },
        timeout=15,
    )
    resp.raise_for_status()
    return reprocessar_pedidos_99(resp.json())


def reprocessar_pedidos_99(pedidos, pausa=0.2):
    """Busca de novo no 99 o detalhe de cada pedido ({ifood_order_id, merchant_id}) e regrava.
    Devolve quantos foram atualizados. Um pedido com erro não para os outros."""
    ok = 0
    for p in pedidos:
        order_id = str(p["ifood_order_id"]).removeprefix("99-")
        if not order_id.isdigit():
            continue
        try:
            det = food99.order_detail(p["merchant_id"], order_id)
            pedido = _mapear_pedido_99(p["merchant_id"], det if isinstance(det, dict) else {})
            if pedido:
                pedido["detalhes_brutos"]["origem"] = "99Food (API)"
                _upsert_pedido_99(pedido)
                ok += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("Não reprocessei o pedido 99 %s: %s", p["ifood_order_id"], exc)
            # Vai pro fim da fila do worker, pra um pedido com erro não travar os outros.
            requests.patch(
                f"{SUPABASE_URL}/rest/v1/pedidos",
                headers=_supabase_headers(),
                params={"ifood_order_id": f"eq.{p['ifood_order_id']}"},
                json={"atualizado_em": _agora_iso()},
                timeout=10,
            )
        time.sleep(pausa)
    return ok


# ---- 99Food (multi-plataforma) ----
# Endpoints dedicados pro 99Food que devolvem o catálogo no MESMO formato do iFood
# (/api/catalogo), pra a tela reaproveitar. O front chama estes quando a loja é 99food.
# `loja` = app_shop_id do 99. Não tocam nos endpoints iFood.
try:
    from food99_automacao import client as food99  # noqa: E402
except Exception:  # pragma: no cover
    food99 = None

FOOD99_CONFIGURADO = bool(os.environ.get("FOOD99_APP_ID") and os.environ.get("FOOD99_APP_SECRET"))


@app.get("/api/99food/catalogo")
@requer_login
def catalogo_99food():
    app_shop_id = str(request.args.get("loja", "")).strip()
    if not app_shop_id:
        raise ValueError("Informe a loja (app_shop_id do 99Food).")
    if not (food99 and FOOD99_CONFIGURADO):
        return jsonify({"erro": "99Food não configurado no servidor (FOOD99_APP_ID/SECRET)."}), 503
    # leve=1: só a leitura v1 (o 99 aceita 2 por loja a cada 2 min), sem o v3 que acha a
    # categoria dos itens sem ID, e aceitando a última lista guardada se o 99 bloquear. É o
    # que a varredura de rupturas de todas as lojas usa.
    leve = request.args.get("leve") == "1"
    try:
        m = food99.list_items(app_shop_id, aceitar_reserva=leve)
    except Exception as exc:
        return jsonify({"erro": _mensagem_erro_99(exc)}), 502

    cat_por_item, catid_por_item, nomes_cat = {}, {}, []
    for c in m.get("categories", []):
        nomes_cat.append(c.get("category_name"))
        for iid in (c.get("app_item_ids") or []):
            if not iid:  # categorias montadas no portal do 99 listam "" pros itens sem ID
                continue
            cat_por_item[iid] = c.get("category_name")
            catid_por_item[iid] = c.get("app_category_id")

    cat_por_nome = {} if leve else _categorias_por_nome_99(app_shop_id) if any(not it.get("app_item_id") for it in m.get("items", [])) else {}

    itens, vistos = [], {}
    for it in m.get("items", []):
        iid = str(it.get("app_item_id") or "").strip()
        sem_id = not iid
        cat_nome, cat_id = cat_por_nome.get(it.get("item_name"), ("Sem categoria", "")) if sem_id else (None, None)
        if sem_id:
            # Item criado no portal do 99 sem "ID do item" (app_item_id): a API não consegue
            # pausar/editar. Gera um ID só de exibição (estável pelo nome) pra tela não
            # misturar esses itens entre si; as rotas de alteração recusam esse prefixo.
            base = hashlib.md5(str(it.get("item_name") or "").encode("utf-8")).hexdigest()[:10]
            vistos[base] = vistos.get(base, 0) + 1
            iid = f"{PREFIXO_SEM_ID_99}{base}" + (f"-{vistos[base]}" if vistos[base] > 1 else "")
        itens.append(
            {
                "itemId": iid,
                "productId": iid,
                "categoria": cat_nome if sem_id else cat_por_item.get(iid, "Sem categoria"),
                "categoryId": cat_id if sem_id else catid_por_item.get(iid, ""),
                "nome": it.get("item_name"),
                "descricao": it.get("short_desc") or it.get("description") or "",
                # No 99 o app_item_id é o "ID do item no PDV"; o app_external_id quase sempre
                # vem vazio em cardápio montado no portal. Mostra um ou outro.
                "codigo_pdv": it.get("app_external_id") or ("" if sem_id else iid),
                "preco": (it.get("price") or 0) / 100.0,  # 99 manda o preço em centavos
                "status": "AVAILABLE" if it.get("status") == 1 else "UNAVAILABLE",
                "foto": _foto_99(it.get("head_img")),
                "semIdIntegracao": sem_id,
            }
        )
    resposta = {"itens": itens, "categorias": sorted(set(filter(None, nomes_cat)))}
    if not leve and food99.v3_em_cache(app_shop_id):
        # O v3 já foi lido acima: manda os complementos junto, sem gastar outra leitura do 99.
        try:
            resposta["complementos"] = _grupos_opcao_99(app_shop_id)
        except Exception as exc:
            logger.warning("Complementos do 99 não foram junto com o cardápio: %s", exc)
    return jsonify(resposta)


def _mensagem_erro_99(exc):
    texto = str(exc)
    if "10005" in texto:
        return "99Food: limite de leituras do cardápio (2 a cada 2 min por loja). Tente de novo em 2 minutos."
    if "10101" in texto:
        return "99Food: loja sem autorização no 99 (vincule a loja ao app no portal do 99)."
    return f"99Food: {texto}"


def _categorias_por_nome_99(app_shop_id):
    """Categoria dos itens SEM app_item_id (cardápio montado no portal do 99: a categoria lista
    "" no lugar do ID, então não dá pra ligar pelo ID).

    No v3 a lista `items` vem na MESMA ordem da concatenação de `categories[].app_item_ids`
    (conferido na loja Fosters Guará), então dá pra casar por posição. Só usa se a ordem se
    confirmar — mesmo tamanho e todo ID não vazio na mesma posição — senão devolve {} e os
    itens ficam "Sem categoria" em vez de cair numa categoria errada. Nome repetido em
    categorias diferentes fica de fora pelo mesmo motivo."""
    try:
        v3 = food99.list_items_v3(app_shop_id)
    except Exception as exc:
        logger.warning("99Food: não consegui ler o v3 pra deduzir categorias: %s", exc)
        return {}
    cats = v3.get("categories", [])
    seq = [(c.get("category_name"), c.get("app_category_id") or "", iid) for c in cats for iid in (c.get("app_item_ids") or [])]
    its = v3.get("items", [])
    if len(seq) != len(its) or any(s[2] and s[2] != (it.get("app_item_id") or "") for s, it in zip(seq, its)):
        logger.info("99Food: ordem do v3 não confere com as categorias; itens sem ID ficam sem categoria.")
        return {}
    mapa, conflito = {}, set()
    for (cat_nome, cat_id, _), it in zip(seq, its):
        # O v1 (o que a tela lista) só traz o que é vendido sozinho. O mesmo nome costuma
        # existir também como complemento (ex: "Burger Original" dentro de um combo) — esse
        # não conta, senão o produto cai em conflito e fica sem categoria.
        if not it.get("is_sold_separately"):
            continue
        nome = it.get("item_name")
        if nome in mapa and mapa[nome][0] != cat_nome:
            conflito.add(nome)
        mapa.setdefault(nome, (cat_nome, cat_id))
    for nome in conflito:
        mapa.pop(nome, None)
    return mapa


PREFIXO_SEM_ID_99 = "sem-id-"
HOST_IMAGENS_99 = "https://img0.didiglobal.com"


def _foto_99(caminho):
    """O 99 devolve a foto como caminho relativo (/static/soda_public/...) no v1 e como
    http:// no v3. Completa com o host de imagens do DiDi e força https (senão o navegador
    busca no domínio do painel e dá 404, ou bloqueia por conteúdo misto)."""
    caminho = str(caminho or "").strip()
    if not caminho:
        return None
    if caminho.startswith("/"):
        return HOST_IMAGENS_99 + caminho
    if caminho.startswith("http://"):
        return "https://" + caminho[len("http://"):]
    return caminho


def _exigir_id_99(item_id):
    if not item_id or item_id.startswith(PREFIXO_SEM_ID_99):
        raise ValueError(
            "Este item foi criado no portal do 99 e não tem \"ID do item\" (app_item_id): a API do 99 "
            "só pausa/edita item com ID, e o portal não deixa preencher esse campo. Pause pelo portal "
            "do 99 ou peça pra subir o cardápio da loja pelo painel (aí todo item ganha ID)."
        )


# ---- Complementos do 99 (opções dentro dos grupos: bebida, acompanhamento, proteína...) ----
# O v3 traz os grupos (`modifier_groups`), mas de cada opção vem só o ID e o preço: a maioria não
# aparece na lista `items`, então fica SEM nome e SEM status. O nome sai, nesta ordem, de: apelido
# dado no painel, lista `items` do v3, pedidos já recebidos da própria loja (o ID muda de loja pra
# loja, então pedido de outra loja não serve).
GRUPO_99 = "99food"  # grupo_id das pausas/apelidos: a opção do 99 vale pra todos os grupos em que está
_nomes_pedidos_99: dict[str, tuple[float, dict]] = {}


def _nomes_opcoes_por_pedidos_99(app_shop_id):
    """{app_item_id: nome} das opções vistas nos últimos pedidos da loja (nome mais recente vence)."""
    guardado = _nomes_pedidos_99.get(app_shop_id)
    if guardado and time.time() - guardado[0] < 600:
        return guardado[1]
    if not SUPABASE_CONFIGURADO:
        return {}
    try:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/pedidos",
            headers=_supabase_headers(),
            params={
                "select": "itens:detalhes_brutos->itens",
                "merchant_id": f"eq.{app_shop_id}",
                "order": "recebido_em.desc",
                "limit": "1000",
            },
            timeout=15,
        )
        resp.raise_for_status()
        pedidos = resp.json()
    except requests.exceptions.RequestException as exc:
        logger.warning("Complementos do 99: não consegui ler nomes nos pedidos: %s", exc)
        return {}
    nomes = {}
    for pedido in pedidos:
        for item in pedido.get("itens") or []:
            for c in item.get("complementos") or []:
                codigo, nome = str(c.get("codigo_pdv") or "").strip(), str(c.get("nome") or "").strip()
                if codigo and nome:
                    nomes.setdefault(codigo, nome)
    _nomes_pedidos_99[app_shop_id] = (time.time(), nomes)
    return nomes


def _montar_grupos_99(v3, apelidos, nomes_pedidos, pausadas):
    """Grupos do v3 no formato de /api/grupos-opcao, com nome/status resolvidos por opção.
    `statusConhecido` False = o 99 não informa o status; vale o que foi pausado pelo painel."""
    itens = v3.get("items") or []
    # O 99 aceita ID repetido (ex: "Pepsi Black" e "Pepsi Black Zero" com o mesmo 170). A pausa é por
    # ID e vale pros dois, então viram uma opção só, com os dois nomes; pausada se algum estiver.
    so_opcao = {}
    for i in itens:
        iid = i.get("app_item_id")
        if not iid or i.get("is_sold_separately"):
            continue
        junto = so_opcao.setdefault(iid, {**i, "nomes": []})
        if i.get("item_name") and i["item_name"] not in junto["nomes"]:
            junto["nomes"].append(i["item_name"])
        if i.get("status") != 1:
            junto["status"] = i.get("status")
        junto["item_name"] = " / ".join(junto["nomes"])
    vendidos = {i["app_item_id"]: i for i in itens if i.get("app_item_id") and i.get("is_sold_separately")}
    sem_id = [i for i in itens if not i.get("app_item_id") and not i.get("is_sold_separately")]
    usos = {}
    for i in itens:
        for gid in i.get("app_modifier_group_ids") or []:
            nomes = usos.setdefault(gid, [])
            if i.get("item_name") and i["item_name"] not in nomes:
                nomes.append(i["item_name"])

    def opcao(iid, preco, chave):
        item = so_opcao.get(iid) or vendidos.get(iid)
        if not iid:
            # Sem ID só dá pra reconhecer pelo preço, e só se houver um único candidato.
            iguais = [i for i in sem_id if i.get("price") == preco]
            item = iguais[0] if len(iguais) == 1 else None
        nome, origem = None, None
        for candidato, de in (
            (apelidos.get(iid) if iid else None, "painel"),
            ((item or {}).get("item_name"), "99"),
            (nomes_pedidos.get(iid) if iid else None, "pedidos"),
        ):
            if candidato:
                nome, origem = candidato, de
                break
        if item:
            status = "AVAILABLE" if item.get("status") == 1 else "UNAVAILABLE"
        else:
            status = "UNAVAILABLE" if iid in pausadas else "AVAILABLE"
        return {
            "id": iid or f"{PREFIXO_SEM_ID_99}{chave}",
            "name": nome or (f"Opção {iid}" if iid else "Opção sem ID"),
            "origemNome": origem,
            "status": status,
            "statusConhecido": bool(item),
            "price": {"value": (preco or 0) / 100.0},
            "externalCode": iid,
            "semIdIntegracao": not iid,
            # O mesmo ID também é vendido sozinho: a pausa é pela lista de itens, não por aqui.
            "tambemItem": iid in vendidos,
        }

    grupos, usados = [], set()
    for pos, mg in enumerate(v3.get("modifier_groups") or []):
        gid_99 = str(mg.get("app_modifier_group_id") or "")
        gid = gid_99 or f"sem-id-grupo-{pos}"  # grupo do portal pode vir sem ID; não misturar entre si
        opcoes = []
        for n, o in enumerate(mg.get("app_mg_items") or []):
            iid = str(o.get("app_item_id") or "").strip()
            usados.add(iid)
            opcoes.append(opcao(iid, o.get("price"), f"{gid}-{n}"))
        grupos.append({"id": gid, "name": (mg.get("modifier_group_name") or "").strip(" :") or "Grupo sem nome", "usadoEm": usos.get(gid_99, []) if gid_99 else [], "options": opcoes})
    # Nada do cardápio pode sumir: o que só existe como opção e não está em grupo nenhum entra aqui.
    soltos = [opcao(iid, i.get("price"), iid) for iid, i in so_opcao.items() if iid not in usados]
    if soltos:
        grupos.append({"id": "fora-dos-grupos", "name": "Fora dos grupos", "usadoEm": [], "options": soltos})
    return grupos


def _grupos_opcao_99(app_shop_id):
    v3 = food99.list_items_v3(app_shop_id, aceitar_reserva=True)
    apelidos = {
        linha["option_id"]: linha["nome"]
        for linha in _complementos("listar", merchant_id=app_shop_id)
        if linha.get("grupo_id") == GRUPO_99 and linha.get("option_id")
    }
    pausadas = set()
    if SUPABASE_CONFIGURADO:
        try:
            abertas = _pausas_rest(
                "GET",
                {"select": "alvo_id", "merchant_id": f"eq.{app_shop_id}", "tipo": "eq.opcao", "encerrada_em": "is.null"},
            )
            pausadas = {str(p["alvo_id"]) for p in abertas}
        except requests.exceptions.RequestException as exc:
            logger.warning("Complementos do 99: não consegui ler as pausas: %s", exc)
    return _montar_grupos_99(v3, apelidos, _nomes_opcoes_por_pedidos_99(app_shop_id), pausadas)


@app.get("/api/99food/complementos")
@requer_login
def complementos_99food():
    app_shop_id = _merchant_id()
    if not (food99 and FOOD99_CONFIGURADO):
        return jsonify({"erro": "99Food não configurado no servidor (FOOD99_APP_ID/SECRET)."}), 503
    try:
        return jsonify(_grupos_opcao_99(app_shop_id))
    except Exception as exc:
        return jsonify({"erro": _mensagem_erro_99(exc)}), 502


@app.patch("/api/99food/complementos/<opcao_id>/status")
@requer_login
def alterar_status_complemento_99food(opcao_id):
    _exigir_id_99(opcao_id)
    dados = request.get_json(silent=True) or {}
    status = dados.get("status")
    nome = str(dados.get("nome", "")).strip()
    motivo = str(dados.get("motivo", "")).strip()[:MOTIVO_MAX]
    if status not in ("AVAILABLE", "UNAVAILABLE"):
        raise ValueError("status deve ser AVAILABLE ou UNAVAILABLE")
    minutos = _prazo_pausa(dados) if status == "UNAVAILABLE" else None
    app_shop_id = _merchant_id()
    if not (food99 and FOOD99_CONFIGURADO):
        return jsonify({"erro": "99Food não configurado no servidor."}), 503
    try:
        food99.update_item_status(app_shop_id, opcao_id, disponivel=(status == "AVAILABLE"))
    except Exception as exc:
        return jsonify({"erro": _mensagem_erro_99(exc)}), 502
    _registrar_mudanca_pausa(
        app_shop_id, "99food", "opcao", opcao_id, status, g.usuario["nome"], nome, opcao_id,
        grupo_id=GRUPO_99, minutos=minutos, motivo=motivo,
    )
    registrar_auditoria(
        g.usuario["nome"],
        "pausar_opcao" if status == "UNAVAILABLE" else "despausar_opcao",
        item_id=opcao_id,
        nome=nome,
        codigo_pdv=opcao_id,
        detalhe="99Food" + (f" · {_descrever_pausa(motivo, minutos)}" if status == "UNAVAILABLE" else ""),
    )
    return jsonify({"id": opcao_id, "status": status, "minutos": minutos})


@app.patch("/api/99food/complementos/<opcao_id>/nome")
@requer_papel(*PAPEIS_QUE_PODEM_CRIAR_ITEM)
def nomear_complemento_99food(opcao_id):
    """Apelido da opção SÓ no painel (o 99 não devolve o nome dela). Não muda nada no 99."""
    _exigir_id_99(opcao_id)
    nome = str((request.get_json(silent=True) or {}).get("nome", "")).strip()[:80]
    if not nome:
        raise ValueError("Informe o nome")
    if not SUPABASE_CONFIGURADO:
        raise RuntimeError("Supabase não configurado no servidor")
    app_shop_id = _merchant_id()
    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/complementos",
        headers={**_supabase_headers(), "Prefer": "resolution=merge-duplicates"},
        json={
            "product_id": f"99:{app_shop_id}:{opcao_id}",
            "option_id": opcao_id,
            "merchant_id": app_shop_id,
            "grupo_id": GRUPO_99,
            "nome": nome,
            "codigo_pdv": opcao_id,
            "atualizado_em": _agora_iso(),
        },
        timeout=10,
    )
    resp.raise_for_status()
    registrar_auditoria(g.usuario["nome"], "editar_opcao", item_id=opcao_id, nome=nome, codigo_pdv=opcao_id, detalhe="99Food · nome só no painel")
    return jsonify({"id": opcao_id, "nome": nome})


@app.patch("/api/99food/itens/<item_id>/status")
@requer_login
def alterar_status_99food(item_id):
    _exigir_id_99(item_id)
    dados = request.get_json(silent=True) or {}
    status = dados.get("status")
    nome = str(dados.get("nome", "")).strip()
    codigo_pdv = str(dados.get("codigo_pdv", "")).strip()
    motivo = str(dados.get("motivo", "")).strip()[:MOTIVO_MAX]
    app_shop_id = str(request.args.get("loja", "") or dados.get("loja", "")).strip()
    if status not in ("AVAILABLE", "UNAVAILABLE"):
        raise ValueError("status deve ser AVAILABLE ou UNAVAILABLE")
    if not app_shop_id:
        raise ValueError("Informe a loja (app_shop_id do 99Food).")
    minutos = _prazo_pausa(dados) if status == "UNAVAILABLE" else None
    if not (food99 and FOOD99_CONFIGURADO):
        return jsonify({"erro": "99Food não configurado no servidor."}), 503
    try:
        food99.update_item_status(app_shop_id, item_id, disponivel=(status == "AVAILABLE"))
    except Exception as exc:
        return jsonify({"erro": f"99Food: {exc}"}), 502
    _registrar_mudanca_pausa(app_shop_id, "99food", "item", item_id, status, g.usuario["nome"], nome, codigo_pdv, minutos=minutos, motivo=motivo)
    detalhe = "99Food"
    if status == "UNAVAILABLE":
        detalhe += f" · {_descrever_pausa(motivo, minutos)}"
    registrar_auditoria(
        g.usuario["nome"],
        "pausar" if status == "UNAVAILABLE" else "despausar",
        item_id=item_id,
        nome=nome,
        codigo_pdv=codigo_pdv,
        detalhe=detalhe,
    )
    return jsonify({"itemId": item_id, "status": status, "minutos": minutos})


@app.patch("/api/99food/itens/<item_id>/preco")
@requer_login
def alterar_preco_99food(item_id):
    _exigir_id_99(item_id)
    dados = request.get_json(silent=True) or {}
    nome = str(dados.get("nome", "")).strip()
    preco_anterior = str(dados.get("preco_anterior", "")).strip()
    app_shop_id = str(request.args.get("loja", "") or dados.get("loja", "")).strip()
    try:
        preco = float(str(dados.get("preco", "")).replace(",", "."))
    except ValueError:
        raise ValueError("Preço inválido")
    if preco <= 0:
        raise ValueError("Preço deve ser maior que zero")
    if not app_shop_id:
        raise ValueError("Informe a loja (app_shop_id do 99Food).")
    if not (food99 and FOOD99_CONFIGURADO):
        return jsonify({"erro": "99Food não configurado no servidor."}), 503
    try:
        food99.update_item_price(app_shop_id, item_id, preco)
    except Exception as exc:
        return jsonify({"erro": f"99Food: {exc}"}), 502
    registrar_auditoria(
        g.usuario["nome"],
        "alterar_preco",
        item_id=item_id,
        nome=nome,
        detalhe="99Food",
        valor_de=preco_anterior,
        valor_para=f"{preco:.2f}",
    )
    return jsonify({"itemId": item_id, "preco": preco})


@app.patch("/api/99food/itens/<item_id>")
@requer_login
def editar_item_99food(item_id):
    """Edição combinada (nome/descrição/preço/PDV) num ÚNICO updateItem v3 — evita várias
    leituras do cardápio (importante por causa do rate-limit do 99)."""
    _exigir_id_99(item_id)
    dados = request.get_json(silent=True) or {}
    app_shop_id = str(request.args.get("loja", "") or dados.get("loja", "")).strip()
    if not app_shop_id:
        raise ValueError("Informe a loja (app_shop_id do 99Food).")
    campos = {}
    if dados.get("nome"):
        campos["item_name"] = str(dados["nome"]).strip()[:50]
    if "descricao" in dados:
        campos["short_desc"] = str(dados.get("descricao") or "").strip()[:300]
    if dados.get("codigo_pdv") is not None:
        campos["app_external_id"] = str(dados.get("codigo_pdv") or "").strip()
    if dados.get("preco") not in (None, ""):
        try:
            preco = float(str(dados["preco"]).replace(",", "."))
        except ValueError:
            raise ValueError("Preço inválido")
        if preco <= 0:
            raise ValueError("Preço deve ser maior que zero")
        campos["price"] = int(round(preco * 100))
    if not campos:
        raise ValueError("Nada para atualizar.")
    if not (food99 and FOOD99_CONFIGURADO):
        return jsonify({"erro": "99Food não configurado no servidor."}), 503
    try:
        food99.update_item_campos(app_shop_id, item_id, **campos)
    except Exception as exc:
        return jsonify({"erro": f"99Food: {exc}"}), 502
    registrar_auditoria(g.usuario["nome"], "editar_item", item_id=item_id, nome=campos.get("item_name", ""), detalhe="99Food")
    return jsonify({"itemId": item_id, "ok": True})


@app.patch("/api/99food/itens/<item_id>/codigo-pdv")
@requer_login
def alterar_codigo_pdv_99food(item_id):
    _exigir_id_99(item_id)
    dados = request.get_json(silent=True) or {}
    codigo = str(dados.get("codigo_pdv", "")).strip()
    nome = str(dados.get("nome", "")).strip()
    app_shop_id = str(request.args.get("loja", "") or dados.get("loja", "")).strip()
    if not app_shop_id:
        raise ValueError("Informe a loja (app_shop_id do 99Food).")
    if not (food99 and FOOD99_CONFIGURADO):
        return jsonify({"erro": "99Food não configurado no servidor."}), 503
    try:
        food99.update_item_campos(app_shop_id, item_id, app_external_id=codigo)
    except Exception as exc:
        return jsonify({"erro": f"99Food: {exc}"}), 502
    registrar_auditoria(g.usuario["nome"], "alterar_codigo_pdv", item_id=item_id, nome=nome, detalhe="99Food", valor_para=codigo)
    return jsonify({"itemId": item_id, "codigo_pdv": codigo})


@app.patch("/api/99food/itens/<item_id>/nome-descricao")
@requer_login
def alterar_nome_descricao_99food(item_id):
    _exigir_id_99(item_id)
    dados = request.get_json(silent=True) or {}
    app_shop_id = str(request.args.get("loja", "") or dados.get("loja", "")).strip()
    campos = {}
    if dados.get("nome"):
        campos["item_name"] = str(dados["nome"]).strip()[:50]
    if "descricao" in dados:
        campos["short_desc"] = str(dados.get("descricao") or "").strip()[:300]
    if not app_shop_id:
        raise ValueError("Informe a loja (app_shop_id do 99Food).")
    if not campos:
        raise ValueError("Nada para atualizar (envie nome e/ou descricao).")
    if not (food99 and FOOD99_CONFIGURADO):
        return jsonify({"erro": "99Food não configurado no servidor."}), 503
    try:
        food99.update_item_campos(app_shop_id, item_id, **campos)
    except Exception as exc:
        return jsonify({"erro": f"99Food: {exc}"}), 502
    registrar_auditoria(
        g.usuario["nome"],
        "editar_item",
        item_id=item_id,
        nome=campos.get("item_name") or str(dados.get("nome", "")).strip(),
        detalhe="99Food",
    )
    return jsonify({"itemId": item_id, **campos})


@app.post("/api/99food/itens")
@requer_papel(*PAPEIS_QUE_PODEM_CRIAR_ITEM)
def criar_item_99food():
    """Cria um item novo no cardápio do 99 (reconstrói o menu + upload v3). Não-destrutivo."""
    dados = request.get_json(silent=True) or {}
    app_shop_id = str(request.args.get("loja", "") or dados.get("loja", "")).strip()
    nome = str(dados.get("nome", "")).strip()
    categoria_id = str(dados.get("categoria_id", "") or dados.get("categoryId", "")).strip()
    pdv = str(dados.get("codigo_pdv", "")).strip()
    descricao = str(dados.get("descricao", "")).strip()
    item_id = str(dados.get("item_id", "")).strip() or None
    try:
        preco = float(str(dados.get("preco", "")).replace(",", "."))
    except ValueError:
        raise ValueError("Preço inválido")
    if not app_shop_id or not nome or not categoria_id or preco <= 0:
        raise ValueError("Informe loja, nome, categoria e preço (> 0).")
    if not (food99 and FOOD99_CONFIGURADO):
        return jsonify({"erro": "99Food não configurado no servidor."}), 503
    try:
        res = food99.criar_item(
            app_shop_id,
            categoria_id=categoria_id,
            nome=nome,
            preco_reais=preco,
            item_id=item_id,
            descricao=descricao,
            pdv=pdv,
        )
    except Exception as exc:
        return jsonify({"erro": f"99Food: {exc}"}), 502
    task = res.get("task") or {}
    if task.get("status") == 2:
        return jsonify({"erro": f"Upload do cardápio falhou: {task.get('message')}"}), 502
    registrar_auditoria(
        g.usuario["nome"], "criar_item", item_id=res["item_id"], nome=nome, detalhe="99Food", valor_para=f"R$ {preco:.2f}"
    )
    return jsonify({"itemId": res["item_id"], "task": task}), 201


# Pool de itens/clientes pra gerar pedido de teste realista no KDS (formato real do 99).
_ITENS_TESTE_99 = [
    ("pizza_margherita_especial_v3", "Pizza Margherita Especial", 4500),
    ("pizza_calabresa_v3", "Pizza Calabresa", 4700),
    ("pizza_atum_v3", "Pizza Atum", 4200),
    ("item_chopp_brahma", "Chopp Caneca Brahma 300ml", 1200),
    ("item_parmegiana", "Parmegiana 570g", 4380),
    ("item_carpaccio", "Carpaccio Peixe Branco 5un", 4000),
    ("item_petit_gateau", "Petit Gateau - 01un", 2200),
    ("item_caipirinha", "Caipirinha de Gin", 2295),
    ("item_red_bull", "Red Bull", 1200),
    ("item_agua", "Água sem Gás 500ml", 600),
]
_CLIENTES_TESTE = ["Ana Lima", "Bruno Alves", "Carla Dias", "Diego Rocha", "Elaine Nunes", "Felipe Souza", "Gabriela Melo", "Hugo Costa"]


@app.post("/api/99food/pedido-teste")
@requer_login
def criar_pedido_teste_99():
    """Gera um pedido de teste no formato REAL do 99 (evento orderNew) e o materializa no KDS
    pelo MESMO código do webhook — pra testar em tempo real direto pela interface."""
    dados = request.get_json(silent=True) or {}
    app_shop_id = str(request.args.get("loja", "") or dados.get("loja", "")).strip()
    if not app_shop_id:
        raise ValueError("Informe a loja (app_shop_id do 99Food).")

    order_id = f"TESTE{int(time.time() * 1000) % 100000000}"

    escolhidos = dados.get("items") or []
    if escolhidos:
        # itens escolhidos na tela (preço vem em REAIS -> converte pra centavos)
        order_items = [
            {
                "app_item_id": str(it.get("item_id") or it.get("itemId") or ""),
                "name": it.get("nome") or it.get("name") or "Item",
                "amount": int(it.get("qtd") or 1),
                "total_price": int(round(float(it.get("preco") or 0) * 100)),
                "sub_item_list": [],
            }
            for it in escolhidos
        ]
    else:
        # nenhum item escolhido -> pega itens REAIS do catálogo da loja (preço já em centavos)
        order_items = []
        if food99 and FOOD99_CONFIGURADO:
            try:
                reais = (food99.list_items(app_shop_id) or {}).get("items", [])
                if reais:
                    amostra = random.sample(reais, k=min(len(reais), random.randint(1, 3)))
                    order_items = [
                        {
                            "app_item_id": it.get("app_item_id"),
                            "name": it.get("item_name"),
                            "amount": random.randint(1, 2),
                            "total_price": it.get("price") or 0,
                            "sub_item_list": [],
                        }
                        for it in amostra
                    ]
            except Exception as exc:
                logger.warning("Não consegui puxar catálogo do 99 pro pedido teste: %s", exc)
        if not order_items:  # fallback se catálogo indisponível
            escolhidos_pool = random.sample(_ITENS_TESTE_99, k=random.randint(1, 3))
            order_items = [
                {"app_item_id": i[0], "name": i[1], "amount": random.randint(1, 2), "total_price": i[2], "sub_item_list": []}
                for i in escolhidos_pool
            ]
    total = sum(it["total_price"] * it["amount"] for it in order_items)
    evento = {
        "app_id": int(app_shop_id) if app_shop_id.isdigit() else app_shop_id,
        "app_shop_id": app_shop_id,
        "type": "orderNew",
        "timestamp": int(time.time()),
        "data": {
            "order_id": order_id,
            "order_info": {
                "order_id": order_id,
                "status": 100,
                "delivery_type": random.choice([1, 2]),
                "pay_type": random.choice([1, 2]),
                "price": {"order_price": total, "real_price": total, "real_pay_price": total, "refund_price": 0},
                "receive_address": {"name": random.choice(_CLIENTES_TESTE)},
                "order_items": order_items,
                "is_test": 1,
            },
        },
    }
    _processar_evento_99(evento)  # mesmo caminho de um pedido real do 99
    registrar_auditoria(g.usuario["nome"], "pedido_teste", item_id=order_id, detalhe="99Food (teste manual)")
    return jsonify({"ok": True, "order_id": f"99-{order_id}", "total": round(total / 100.0, 2)}), 201


# ---- Status das lojas (aberta/fechada) ----
# Quem mantém isso atualizado o tempo todo é o worker (worker/monitor.py), que grava em
# `status_lojas` (estado atual) e `status_lojas_historico` (cada mudança). Sem worker rodando,
# a tela consulta ao vivo e grava do mesmo jeito — só que aí só atualiza com a tela aberta.

def _status_ifood(merchant_id):
    """Interpreta GET /merchants/{id}/status: a loja está aberta se ALGUMA operação/canal está
    `available`. O motivo vem do `message` da operação + validações que não estão OK (ex:
    is-connected = "Gestor de Pedidos ou PDV desconectado", opening-hours, interrupções)."""
    operacoes = com_retry(get_merchant_status, merchant_id) or []
    aberta = any(op.get("available") for op in operacoes)
    problemas = []
    for op in operacoes:
        for v in op.get("validations") or []:
            if v.get("state") not in ("OK", None):
                msg = v.get("message") or {}
                problemas.append({"id": v.get("id"), "estado": v.get("state"), "titulo": msg.get("title"), "detalhe": msg.get("subtitle")})
    principal = (operacoes[0].get("message") or {}) if operacoes else {}
    motivo = " — ".join(x for x in (principal.get("title"), principal.get("subtitle")) if x) or None
    estado = operacoes[0].get("state") if operacoes else None
    return {"aberta": aberta, "estado": estado, "motivo": motivo, "problemas": problemas, "detalhes": operacoes}


def _status_99(app_shop_id):
    if not (food99 and FOOD99_CONFIGURADO):
        return {"aberta": None, "estado": None, "motivo": "99Food não configurado no servidor.", "problemas": [], "detalhes": None}
    detalhe = food99.shop_detail(app_shop_id) or {}
    sub = detalhe.get("sub_biz_status")
    return {
        "aberta": sub == 1,
        "estado": str(sub) if sub is not None else None,
        "motivo": food99.SUB_STATUS_LOJA.get(sub, f"status {sub}"),
        "problemas": [],
        "detalhes": {k: detalhe.get(k) for k in ("biz_status", "sub_biz_status", "auto_switch", "shop_name")},
    }


def verificar_status_loja(loja):
    """Consulta a plataforma da loja e devolve o estado normalizado. Nunca levanta: falha de
    consulta vira aberta=None com o erro no motivo."""
    plataforma = loja.get("plataforma") or "ifood"
    try:
        status = _status_99(loja["merchant_id"]) if plataforma == "99food" else _status_ifood(loja["merchant_id"])
    except Exception as exc:
        logger.warning("Falha ao consultar status da loja %s: %s", loja.get("merchant_id"), exc)
        status = {"aberta": None, "estado": "ERRO_CONSULTA", "motivo": f"Não consegui consultar: {exc}"[:300], "problemas": [], "detalhes": None}
    return {**status, "merchant_id": loja["merchant_id"], "plataforma": plataforma, "nome": loja.get("nome")}


def registrar_status_loja(status):
    """Grava o estado atual em `status_lojas` e, se mudou (aberta/fechada ou motivo), uma linha
    em `status_lojas_historico`. Devolve True se mudou."""
    agora = _agora_iso()
    anterior = requests.get(
        f"{SUPABASE_URL}/rest/v1/status_lojas",
        headers=_supabase_headers(),
        params={"select": "aberta,estado,motivo,mudou_em", "merchant_id": f"eq.{status['merchant_id']}"},
        timeout=10,
    )
    anterior.raise_for_status()
    linha_anterior = anterior.json()[0] if anterior.json() else None
    # Consulta que falhou (rede, limite de chamadas do 99...) NÃO apaga o último estado bom:
    # gravar aberta=None faria a próxima verificação perder a virada aberta↔fechada (e o aviso).
    if status.get("aberta") is None and linha_anterior and linha_anterior.get("aberta") is not None:
        logger.info("Status da loja %s não veio (%s) — mantendo o último conhecido.", status["merchant_id"], status.get("motivo"))
        return False
    mudou = linha_anterior is None or linha_anterior.get("aberta") != status["aberta"] or linha_anterior.get("motivo") != status["motivo"]
    linha = {
        "merchant_id": status["merchant_id"],
        "plataforma": status["plataforma"],
        "aberta": status["aberta"],
        "estado": status["estado"],
        "motivo": status["motivo"],
        "detalhes": {"problemas": status["problemas"], "bruto": status["detalhes"]},
        "verificado_em": agora,
        "mudou_em": agora if mudou else linha_anterior["mudou_em"],
    }
    resp = requests.post(
        f"{SUPABASE_URL}/rest/v1/status_lojas",
        headers={**_supabase_headers(), "Prefer": "resolution=merge-duplicates"},
        json=linha,
        timeout=10,
    )
    resp.raise_for_status()
    if mudou:
        requests.post(
            f"{SUPABASE_URL}/rest/v1/status_lojas_historico",
            headers=_supabase_headers(),
            json={k: status[k] for k in ("merchant_id", "plataforma", "aberta", "estado", "motivo")},
            timeout=10,
        ).raise_for_status()
        # WhatsApp só na virada aberta ↔ fechada (troca de motivo com a loja já fechada não avisa).
        alertas.avisar_mudanca_loja(
            status,
            linha_anterior.get("aberta") if linha_anterior else None,
            linha_anterior.get("estado") if linha_anterior else None,
        )
    return mudou


def _todas_lojas():
    """TODAS as lojas, de todos os clientes — só pra uso interno (worker, nomes). Em rota de
    usuário, use _lojas_do_usuario()."""
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/lojas",
        headers=_supabase_headers(),
        params={"select": "*,cliente:clientes(id,nome,slug)", "order": "criado_em.asc"},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


def _lojas_do_usuario(papeis=None):
    """Lojas que o usuário logado acessa (super admin: todas), cada uma com o `papel` dele nela.
    `papeis` restringe às lojas onde ele tem um desses papéis (ex.: financeiro)."""
    lojas = []
    for loja in _todas_lojas():
        papel = _papel_na_loja(g.usuario, loja["merchant_id"])
        if papel and (papeis is None or papel in papeis):
            lojas.append({**loja, "papel": papel})
    return lojas


def _verificar_e_gravar(loja):
    """Consulta a plataforma agora e grava em `status_lojas` (dispara o aviso se virou)."""
    status = verificar_status_loja(loja)
    try:
        registrar_status_loja(status)
    except requests.exceptions.RequestException as exc:
        logger.warning("Não gravei status da loja %s (rodou a migration 009?): %s", loja["merchant_id"], exc)
    status.pop("detalhes", None)
    return {**status, "verificado_em": _agora_iso()}


# Sem monitor, o Painel consulta ao vivo só as lojas cujo status gravado é mais velho que isso.
# O `verificado_em` no Supabase funciona como cache compartilhado entre instâncias da Vercel e
# usuários — respeita o limite do 99 (shop/detail: 1 chamada/60s por loja, erro 10005).
IDADE_MAX_STATUS_SEM_MONITOR = 60


def _atualizar_status_vencidos(lojas):
    """Com o monitor parado, reconsulta as lojas com status vencido (ou sem status). Nunca levanta:
    se algo falhar, o Painel mostra o último estado gravado."""
    from concurrent.futures import ThreadPoolExecutor

    try:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/status_lojas",
            headers=_supabase_headers(),
            params={"select": "merchant_id,verificado_em", "merchant_id": _filtro_in(l["merchant_id"] for l in lojas)},
            timeout=10,
        )
        resp.raise_for_status()
        verificado = {s["merchant_id"]: _iso_para_dt(s.get("verificado_em")) for s in resp.json()}
    except requests.exceptions.RequestException as exc:
        logger.warning("visão geral: não li status_lojas pra ver o que venceu: %s", exc)
        return
    agora = datetime.now(timezone.utc)
    vencidas = [
        l for l in lojas
        if not verificado.get(l["merchant_id"])
        or (agora - verificado[l["merchant_id"]]).total_seconds() > IDADE_MAX_STATUS_SEM_MONITOR
    ]
    if not vencidas:
        return
    with ThreadPoolExecutor(max_workers=min(10, len(vencidas))) as pool:
        list(pool.map(_verificar_e_gravar, vencidas))


@app.get("/api/lojas/status")
@requer_login
def get_status_lojas():
    """Estado aberta/fechada das lojas do usuário (iFood e 99). Com o monitor ativo, lê
    o que ele gravou (atualizado a cada minuto); sem monitor, ou com ?ao_vivo=1, consulta as
    plataformas agora e grava."""
    ativo, heartbeat = _monitor_ativo()
    lojas = _lojas_do_usuario()
    if ativo and request.args.get("ao_vivo") != "1":
        resp = requests.get(f"{SUPABASE_URL}/rest/v1/status_lojas", headers=_supabase_headers(), params={"select": "*"}, timeout=10)
        resp.raise_for_status()
        por_loja = {s["merchant_id"]: s for s in resp.json()}
        resultado = []
        for loja in lojas:
            s = por_loja.get(loja["merchant_id"]) or {}
            resultado.append({
                "merchant_id": loja["merchant_id"],
                "nome": loja.get("nome"),
                "plataforma": loja.get("plataforma") or "ifood",
                "aberta": s.get("aberta"),
                "estado": s.get("estado"),
                "motivo": s.get("motivo"),
                "problemas": (s.get("detalhes") or {}).get("problemas") or [],
                "verificado_em": s.get("verificado_em"),
                "mudou_em": s.get("mudou_em"),
            })
    else:
        # Uma thread por loja: em série, 8 lojas levavam ~30s (cada uma consulta a plataforma e
        # grava no Supabase). A ordem do resultado segue a de `lojas`.
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=max(1, min(10, len(lojas)))) as pool:
            resultado = list(pool.map(_verificar_e_gravar, lojas))

        # Consulta que falhou agora (ex.: limite de 1 chamada/min do 99) mostra o último estado
        # bom gravado, marcado com a hora em que foi verificado, em vez de "sem status".
        falhas = [r for r in resultado if r.get("aberta") is None]
        if falhas:
            try:
                resp = requests.get(f"{SUPABASE_URL}/rest/v1/status_lojas", headers=_supabase_headers(), params={"select": "*"}, timeout=10)
                resp.raise_for_status()
                gravados = {s["merchant_id"]: s for s in resp.json()}
                for r in falhas:
                    g = gravados.get(r["merchant_id"])
                    if g and g.get("aberta") is not None:
                        r.update({"aberta": g["aberta"], "estado": g.get("estado"), "motivo": g.get("motivo"), "verificado_em": g.get("verificado_em")})
            except requests.exceptions.RequestException as exc:
                logger.warning("Não consegui ler o último status gravado: %s", exc)
    return jsonify({
        "monitor": {"ativo": ativo, "ultimo_ping": (heartbeat or {}).get("ultimo_ping"), "info": (heartbeat or {}).get("info")},
        "lojas": resultado,
    })


@app.get("/api/visao-geral")
@requer_login
def get_visao_geral():
    """Resumo de TODAS as lojas pro Painel, só com o que já está no Supabase (não consulta o
    iFood nem o 99, que têm limite de chamadas): último status aberta/fechada gravado, pausas
    abertas feitas pelo painel e pedidos de hoje (fuso de Brasília). O valor faturado só vai
    para quem pode ver o financeiro."""
    from concurrent.futures import ThreadPoolExecutor

    hoje = (datetime.now(timezone.utc) - timedelta(hours=3)).date()

    def ler(tabela, params):
        try:
            r = requests.get(f"{SUPABASE_URL}/rest/v1/{tabela}", headers=_supabase_headers(), params=params, timeout=10)
            r.raise_for_status()
            return r.json()
        except requests.exceptions.RequestException as exc:
            logger.warning("visão geral: não consegui ler %s: %s", tabela, exc)
            return None

    lojas = _lojas_do_usuario()
    if not lojas:
        return jsonify({"hoje": hoje.isoformat(), "monitor": {"ativo": False, "ultimo_ping": None}, "lojas": []})
    so_minhas = _filtro_in(l["merchant_id"] for l in lojas)
    ativo, heartbeat = _monitor_ativo()
    if not ativo:
        # Sem o worker, ninguém atualiza status_lojas — sem isso o Painel mostrava o estado de
        # dias atrás (loja aberta e vendendo aparecendo "Fechada pelo resto do dia").
        _atualizar_status_vencidos(lojas)
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_status = pool.submit(ler, "status_lojas", {"select": "merchant_id,aberta,estado,motivo,verificado_em,mudou_em", "merchant_id": so_minhas})
        f_pausas = pool.submit(ler, "pausas", {"select": "merchant_id,tipo", "encerrada_em": "is.null", "merchant_id": so_minhas, "limit": 5000})
        f_pedidos = pool.submit(ler, "pedidos", {
            "select": "merchant_id,status,total",
            "recebido_em": f"gte.{hoje.isoformat()}T00:00:00-03:00",
            "merchant_id": so_minhas,
            "limit": 10000,
        })
        status = {s["merchant_id"]: s for s in (f_status.result() or [])}
        pausas, pedidos = f_pausas.result(), f_pedidos.result()

    pausas_por_loja = {}
    for p in pausas or []:
        pausas_por_loja[p["merchant_id"]] = pausas_por_loja.get(p["merchant_id"], 0) + 1
    pedidos_por_loja = {}
    for p in pedidos or []:
        linha = pedidos_por_loja.setdefault(p["merchant_id"], {"pedidos": 0, "cancelados": 0, "faturamento": 0.0})
        if p.get("status") == "CANCELADO":
            linha["cancelados"] += 1
        else:
            linha["pedidos"] += 1
            linha["faturamento"] += _num(p.get("total"))

    resultado = []
    for loja in lojas:
        mid = loja["merchant_id"]
        s = status.get(mid) or {}
        ped = pedidos_por_loja.get(mid) or {"pedidos": 0, "cancelados": 0, "faturamento": 0.0}
        resultado.append({
            "merchant_id": mid,
            "nome": loja.get("nome"),
            "plataforma": loja.get("plataforma") or "ifood",
            "aberta": s.get("aberta"),
            "estado": s.get("estado"),
            "motivo": s.get("motivo"),
            "verificado_em": s.get("verificado_em"),
            "mudou_em": s.get("mudou_em"),
            "pausas_abertas": pausas_por_loja.get(mid, 0) if pausas is not None else None,
            "pedidos_hoje": ped["pedidos"] if pedidos is not None else None,
            "cancelados_hoje": ped["cancelados"] if pedidos is not None else None,
            "faturamento_hoje": round(ped["faturamento"], 2) if (pedidos is not None and loja["papel"] in ("administrador", "gerente")) else None,
        })
    return jsonify({
        "hoje": hoje.isoformat(),
        "monitor": {"ativo": ativo, "ultimo_ping": (heartbeat or {}).get("ultimo_ping")},
        "lojas": resultado,
    })


@app.get("/api/lojas/status/historico")
@requer_login
def get_historico_status_lojas():
    params = {"select": "*", "order": "em.desc", "limit": min(int(request.args.get("limite", 100)), 500)}
    merchant = request.args.get("merchant")
    if merchant:
        _exigir_loja(merchant)
        params["merchant_id"] = f"eq.{merchant}"
    elif not g.usuario["super_admin"]:
        if not g.usuario["acessos"]:
            return jsonify([])
        params["merchant_id"] = _filtro_in(g.usuario["acessos"])
    resp = requests.get(f"{SUPABASE_URL}/rest/v1/status_lojas_historico", headers=_supabase_headers(), params=params, timeout=10)
    resp.raise_for_status()
    return jsonify(resp.json())


# ---- Financeiro ----
MAX_DIAS_FINANCEIRO = 93


def _periodo():
    """?inicio=AAAA-MM-DD&fim=AAAA-MM-DD (padrão: últimos 7 dias, incluindo hoje)."""
    hoje = date.today()
    try:
        fim = date.fromisoformat(request.args.get("fim") or hoje.isoformat())
        inicio = date.fromisoformat(request.args.get("inicio") or (fim - timedelta(days=6)).isoformat())
    except ValueError as exc:
        raise ValueError("Datas devem estar no formato AAAA-MM-DD.") from exc
    if inicio > fim:
        raise ValueError("A data inicial é depois da final.")
    if (fim - inicio).days + 1 > MAX_DIAS_FINANCEIRO:
        raise ValueError(f"Período máximo: {MAX_DIAS_FINANCEIRO} dias.")
    return inicio, fim


def _num(v):
    if isinstance(v, dict):
        v = v.get("value")
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


@app.get("/api/financeiro/resumo")
@requer_papel("administrador", "gerente")
def get_resumo_financeiro():
    """Resumo a partir dos pedidos que entraram no painel (iFood + 99), por dia, plataforma,
    loja, forma de pagamento e tipo. É o "faturamento bruto operacional" — o valor que o cliente
    pagou. O que a plataforma de fato repassa (descontadas comissão/taxas) está em
    /api/financeiro/ifood. `?todas=1` soma todas as lojas em que o usuário é administrador ou
    gerente; sem isso, só a loja atual."""
    inicio, fim = _periodo()
    params = {
        "select": "id,ifood_order_id,merchant_id,status,tipo,pagamento,total,recebido_em",
        "and": f"(recebido_em.gte.{inicio.isoformat()}T00:00:00-03:00,recebido_em.lt.{(fim + timedelta(days=1)).isoformat()}T00:00:00-03:00)",
        "order": "recebido_em.asc",
        "limit": 10000,
    }
    lojas_financeiro = _lojas_do_usuario(("administrador", "gerente"))
    if request.args.get("todas") == "1":
        params["merchant_id"] = _filtro_in(l["merchant_id"] for l in lojas_financeiro)
    else:
        params["merchant_id"] = f"eq.{_merchant_id()}"
    resp = requests.get(f"{SUPABASE_URL}/rest/v1/pedidos", headers=_supabase_headers(), params=params, timeout=15)
    resp.raise_for_status()
    pedidos = resp.json()

    nomes_lojas = {l["merchant_id"]: l.get("nome") for l in lojas_financeiro}
    por_dia, por_plataforma, por_loja, por_pagamento, por_tipo = {}, {}, {}, {}, {}

    def somar(mapa, chave, valor, cancelado):
        linha = mapa.setdefault(chave, {"chave": chave, "pedidos": 0, "faturamento": 0.0, "cancelados": 0, "valor_cancelado": 0.0})
        if cancelado:
            linha["cancelados"] += 1
            linha["valor_cancelado"] += valor
        else:
            linha["pedidos"] += 1
            linha["faturamento"] += valor

    total_validos = total_cancelados = 0
    faturamento = valor_cancelado = 0.0
    for p in pedidos:
        valor = _num(p.get("total"))
        cancelado = p.get("status") == "CANCELADO"
        # Dia no fuso de Brasília (o Supabase devolve em UTC).
        dia = (datetime.fromisoformat(p["recebido_em"].replace("Z", "+00:00")) - timedelta(hours=3)).date().isoformat()
        plataforma = "99Food" if str(p.get("ifood_order_id") or "").startswith("99-") else "iFood"
        somar(por_dia, dia, valor, cancelado)
        somar(por_plataforma, plataforma, valor, cancelado)
        somar(por_loja, nomes_lojas.get(p.get("merchant_id"), p.get("merchant_id")), valor, cancelado)
        somar(por_pagamento, p.get("pagamento") or "Não informado", valor, cancelado)
        somar(por_tipo, p.get("tipo") or "—", valor, cancelado)
        if cancelado:
            total_cancelados += 1
            valor_cancelado += valor
        else:
            total_validos += 1
            faturamento += valor

    # Dias sem pedido também aparecem (zerados), pra série não ter buraco.
    dia = inicio
    while dia <= fim:
        por_dia.setdefault(dia.isoformat(), {"chave": dia.isoformat(), "pedidos": 0, "faturamento": 0.0, "cancelados": 0, "valor_cancelado": 0.0})
        dia += timedelta(days=1)

    def ordenado(mapa, por_valor=True):
        linhas = list(mapa.values())
        return sorted(linhas, key=lambda l: -l["faturamento"]) if por_valor else sorted(linhas, key=lambda l: l["chave"])

    return jsonify({
        "inicio": inicio.isoformat(),
        "fim": fim.isoformat(),
        "totais": {
            "pedidos": total_validos,
            "faturamento": round(faturamento, 2),
            "ticket_medio": round(faturamento / total_validos, 2) if total_validos else 0,
            "cancelados": total_cancelados,
            "valor_cancelado": round(valor_cancelado, 2),
            "taxa_cancelamento": round(100 * total_cancelados / (total_validos + total_cancelados), 1) if (total_validos + total_cancelados) else 0,
        },
        "por_dia": ordenado(por_dia, por_valor=False),
        "por_plataforma": ordenado(por_plataforma),
        "por_loja": ordenado(por_loja),
        "por_pagamento": ordenado(por_pagamento),
        "por_tipo": ordenado(por_tipo),
    })


@app.get("/api/financeiro/ifood")
@requer_papel("administrador", "gerente")
def get_financeiro_ifood():
    """Dados financeiros OFICIAIS do iFood (Financial API v3) da loja atual: vendas, repasses e
    eventos financeiros (comissão, taxas, ajustes). Cada bloco é independente: se um falhar,
    os outros ainda voltam, com o erro no campo `erros`."""
    inicio, fim = _periodo()
    merchant_id = _merchant_id()
    resultado = {"inicio": inicio.isoformat(), "fim": fim.isoformat(), "vendas": [], "repasses": {}, "eventos": [], "erros": {}}
    for chave, func in (("vendas", get_sales), ("repasses", get_settlements), ("eventos", get_financial_events)):
        try:
            resultado[chave] = com_retry(func, merchant_id, inicio, fim)
        except requests.exceptions.HTTPError as exc:
            corpo = exc.response.text[:300] if exc.response is not None else str(exc)
            resultado["erros"][chave] = corpo
            logger.warning("Financial API (%s) falhou: %s", chave, corpo)

    # Formato confirmado com vendas reais do sandbox: saleGrossValue {bag, deliveryFee,
    # serviceFee}, benefits.totalValue, payments.methods[], billingSummary {saleBalance,
    # billingEntries[]} (saldo da venda depois de comissões/taxas — vem 0 até o iFood fechar).
    linhas = []
    for v in resultado["vendas"]:
        bruto = v.get("saleGrossValue") or {}
        cobranca = v.get("billingSummary") or {}
        valor_bruto = _num(bruto.get("bag")) + _num(bruto.get("deliveryFee")) + _num(bruto.get("serviceFee"))
        linhas.append({
            "id": v.get("id"),
            "codigo": v.get("shortId"),
            "data": v.get("createdAt"),
            "status": v.get("currentStatus"),
            "canal": v.get("salesChannel"),
            "itens": _num(bruto.get("bag")),
            "taxa_entrega": _num(bruto.get("deliveryFee")),
            "taxa_servico": _num(bruto.get("serviceFee")),
            "bruto": round(valor_bruto, 2),
            "beneficios": _num((v.get("benefits") or {}).get("totalValue")),
            "saldo": _num(cobranca.get("saleBalance")),
            "lancamentos": cobranca.get("billingEntries") or [],
            "pagamentos": ", ".join(
                f"{m.get('method')}{' ' + m['card']['brand'] if (m.get('card') or {}).get('brand') else ''}"
                for m in (v.get("payments") or {}).get("methods") or []
            ),
            "entrega": ((v.get("delivery") or {}).get("deliveryParameters") or {}).get("deliveryProduct"),
        })
    validas = [l for l in linhas if l["status"] != "CANCELLED"]
    repasses = resultado["repasses"] if isinstance(resultado["repasses"], dict) else {}
    resultado["vendas"] = linhas
    resultado["totais"] = {
        "vendas": len(validas),
        "canceladas": len(linhas) - len(validas),
        "bruto": round(sum(l["bruto"] for l in validas), 2),
        "taxa_entrega": round(sum(l["taxa_entrega"] for l in validas), 2),
        "beneficios": round(sum(l["beneficios"] for l in validas), 2),
        "saldo_vendas": round(sum(l["saldo"] for l in validas), 2),
        "saldo_repasses": _num(repasses.get("balance")),
        "qtd_repasses": len(repasses.get("settlements") or []),
    }
    return jsonify(resultado)


# --------------------------------------------------------------------------- Desempenho
# Equivalente à aba "Desempenho" do Portal do Parceiro: vendas, promoções/ROI, tempos de operação,
# cancelamentos, clientes e avaliações. Agregação em server/desempenho.py. Cada bloco é
# independente: se uma API falhar, os outros blocos voltam e o erro vai em `erros`.

_CACHE_DESEMPENHO = {}
CACHE_DESEMPENHO_SEG = 180


def _lojas_ifood_alvo(todas):
    """Loja atual, ou todas as lojas iFood em que o usuário é administrador/gerente (`?todas=1`)."""
    if todas:
        lojas = [l for l in _lojas_do_usuario(("administrador", "gerente")) if (l.get("plataforma") or "ifood") == "ifood"]
        if lojas:
            return lojas
    merchant_id = _merchant_id()
    try:
        cadastradas = {l["merchant_id"]: l for l in _lojas_do_usuario()}
    except requests.exceptions.RequestException:
        cadastradas = {}
    loja = cadastradas.get(merchant_id) or {"merchant_id": merchant_id, "nome": "", "plataforma": "ifood"}
    if (loja.get("plataforma") or "ifood") != "ifood":
        raise ValueError("Desempenho usa as APIs do iFood — selecione uma loja iFood (o 99Food não tem API de relatórios).")
    return [loja]


def _pedidos_para_clientes(merchant_ids, fim):
    """Histórico de pedidos não cancelados (até `fim`) com o id do cliente, pra segmentação."""
    pedidos = []
    for mid in merchant_ids:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/pedidos",
            headers=_supabase_headers(),
            params={
                "select": "cliente,recebido_em,status,anteriores:detalhes_brutos->customer->>ordersCountOnMerchant",
                "merchant_id": f"eq.{mid}",
                "status": "neq.CANCELADO",
                "recebido_em": f"lte.{fim.isoformat()}T23:59:59",
                "order": "recebido_em.asc",
                "limit": "50000",
            },
            timeout=20,
        )
        resp.raise_for_status()
        for p in resp.json():
            cliente = p.get("cliente") or {}
            anteriores = p.get("anteriores")
            pedidos.append({
                "cliente_id": cliente.get("id"),
                "nome": cliente.get("name"),
                "quando": desempenho._dt(p.get("recebido_em")),
                "anteriores": int(anteriores) if str(anteriores or "").isdigit() else None,
            })
    return pedidos


def _completar_motivos_cancelamento(linhas):
    """A Sales API só traz o código do cancelamento; o motivo por extenso (e origem/estágio) está
    no evento CAN que o polling já gravou em `eventos_ifood`. O id da venda é o id do pedido."""
    canceladas = {l["id"]: l for l in linhas if l.get("cancelamento") and l.get("id")}
    ids = list(canceladas)
    for i in range(0, len(ids), 100):
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/eventos_ifood",
            headers=_supabase_headers(),
            params={"select": "pedido_ifood_id,payload", "pedido_ifood_id": f"in.({','.join(ids[i:i + 100])})", "payload->>code": "eq.CAN"},
            timeout=15,
        )
        resp.raise_for_status()
        for ev in resp.json():
            desempenho.completar_cancelamento(canceladas.get(ev["pedido_ifood_id"]), (ev.get("payload") or {}).get("metadata"))


def _desempenho_da_loja(loja, inicio, fim):
    """Tudo que vem do iFood pra UMA loja. Roda em thread (uma por loja)."""
    mid, nome = loja["merchant_id"], loja.get("nome") or ""
    saida = {"merchant_id": mid, "linhas": [], "analytics": {}, "resumo_avaliacoes": None, "avaliacoes": [], "erros": {}}

    def tentar(chave, func):
        try:
            return com_retry(func)
        except requests.exceptions.HTTPError as exc:
            corpo = exc.response.text[:300] if exc.response is not None else str(exc)
            saida["erros"][chave] = f"{nome or mid}: {corpo}"
            logger.warning("Desempenho (%s, %s) falhou: %s", chave, mid, corpo)
        except Exception as exc:  # noqa: BLE001 — um bloco não derruba os outros
            saida["erros"][chave] = f"{nome or mid}: {exc}"
            logger.warning("Desempenho (%s, %s) falhou: %s", chave, mid, exc)
        return None

    vendas = tentar("vendas", lambda: get_sales(mid, inicio, fim)) or []
    saida["linhas"] = [desempenho.linha_venda(v, nome) for v in vendas]
    for chave, agg, filtro in desempenho.consultas_analytics():
        saida["analytics"][chave] = tentar("analytics", lambda: ifood_analytics.get_kpis(mid, inicio, fim, agg, filtro)) or []
    saida["resumo_avaliacoes"] = tentar("avaliacoes", lambda: ifood_avaliacoes.get_resumo(mid))
    avals = tentar("avaliacoes", lambda: ifood_avaliacoes.get_avaliacoes(mid, inicio, fim)) or []
    saida["avaliacoes"] = [{**a, "_loja": nome} for a in avals]
    return saida


@app.get("/api/desempenho")
@requer_papel("administrador", "gerente")
def get_desempenho():
    from concurrent.futures import ThreadPoolExecutor

    inicio, fim = _periodo()
    todas = request.args.get("todas") == "1"
    lojas = _lojas_ifood_alvo(todas)
    chave_cache = (tuple(sorted(l["merchant_id"] for l in lojas)), inicio, fim)
    em_cache = _CACHE_DESEMPENHO.get(chave_cache)
    if em_cache and time.time() - em_cache[0] < CACHE_DESEMPENHO_SEG and request.args.get("atualizar") != "1":
        return jsonify(em_cache[1])

    # Uma thread por loja (até 16): na Vercel a função tem 60s, e uma loja com 30 dias de vendas
    # leva ~10-15s na 1ª consulta. Limites do iFood: Sales 1000 req/min, Analytics 500 req/min.
    with ThreadPoolExecutor(max_workers=min(16, len(lojas))) as pool:
        por_loja = list(pool.map(lambda l: _desempenho_da_loja(l, inicio, fim), lojas))

    linhas = [l for p in por_loja for l in p["linhas"]]
    erros = {}
    try:
        _completar_motivos_cancelamento(linhas)
    except requests.exceptions.RequestException as exc:
        logger.warning("Não consegui completar motivos de cancelamento: %s", exc)
    for p in por_loja:
        for k, v in p["erros"].items():
            erros.setdefault(k, []).append(v)

    clientes = None
    try:
        clientes = desempenho.segmentar_clientes(_pedidos_para_clientes([l["merchant_id"] for l in lojas], fim), inicio, fim)
    except requests.exceptions.RequestException as exc:
        erros.setdefault("clientes", []).append(str(exc)[:300])

    resultado = {
        "inicio": inicio.isoformat(),
        "fim": fim.isoformat(),
        "lojas": [{"merchant_id": l["merchant_id"], "nome": l.get("nome")} for l in lojas],
        "analytics_ate": min(fim, ifood_analytics.ultimo_dia_disponivel()).isoformat(),
        "vendas": desempenho.resumir_vendas(linhas, inicio, fim),
        "promocoes": desempenho.resumir_promocoes(linhas),
        "operacao": desempenho.resumir_operacao(linhas),
        "cancelamentos": desempenho.resumir_cancelamentos(linhas),
        "analytics": desempenho.juntar_analytics([p["analytics"] for p in por_loja]),
        "clientes": clientes,
        "avaliacoes": desempenho.resumir_avaliacoes([p["resumo_avaliacoes"] for p in por_loja], [a for p in por_loja for a in p["avaliacoes"]]),
        # pedido a pedido, pros relatórios CSV de vendas e de promoções
        "linhas": linhas,
        "erros": erros,
    }
    _CACHE_DESEMPENHO[chave_cache] = (time.time(), resultado)
    return jsonify(resultado)


if __name__ == "__main__":
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    logger.info("Servidor iniciando (debug=%s)", debug)
    # host 0.0.0.0: acessível por outros dispositivos na mesma rede local (não só localhost).
    app.run(host="0.0.0.0", port=5000, debug=debug)
