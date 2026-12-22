import sqlite3
import os
import json
import time
import threading
from config import Config
from logger import logger

BASE_DIR = getattr(Config, 'BASE_DIR', os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.getenv("JELLYBOT_DB_PATH") or os.path.join(BASE_DIR, "jellybot.db")
_WAL_CONFIGURADO = set()
_WAL_LOCK = threading.Lock()
_PROGRESSO_THROTTLE = {}
_PROGRESSO_LOCK = threading.Lock()
PROGRESSO_THROTTLE_SEGUNDOS = 2.5


def get_connection():
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    if DB_PATH not in _WAL_CONFIGURADO:
        with _WAL_LOCK:
            if DB_PATH not in _WAL_CONFIGURADO:
                try:
                    conn.execute("PRAGMA journal_mode=WAL;")
                    _WAL_CONFIGURADO.add(DB_PATH)
                except sqlite3.Error as e:
                    logger.warning(f"⚠️ Não foi possível ativar WAL no SQLite: {e}")
    return conn


def init_db():
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS midias (
                media_id TEXT PRIMARY KEY,
                tmdb_id TEXT,
                tipo TEXT,
                titulo TEXT,
                ano TEXT,
                qualidade TEXT,
                msg_id_telegram TEXT,
                caminho_strm TEXT,
                status TEXT,
                criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS indexadores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nome TEXT UNIQUE,
                url TEXT,
                ativo INTEGER DEFAULT 1
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS configuracoes (
                chave TEXT PRIMARY KEY,
                valor TEXT,
                atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS fila (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                media_id TEXT UNIQUE,
                tipo TEXT,
                tmdb_id TEXT,
                titulo TEXT,
                ano TEXT,
                qualidade TEXT,
                url_fonte TEXT,
                tmdb_json TEXT,
                status TEXT DEFAULT 'PENDING',
                progresso_texto TEXT DEFAULT 'Aguardando na fila...',
                erro_msg TEXT,
                criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cursor.execute("SELECT COUNT(*) FROM indexadores")
        if cursor.fetchone()[0] == 0:
            indexadores_padrao = [
                ("FenixFlix", Config.FENIXFLIX_URL, 1),
                ("SuperFlix / Torrentio", "https://torrentio.strem.fun", 1),
                ("FrostStream", Config.FROSTSTREAM_URL, 0),
            ]
            cursor.executemany(
                "INSERT OR IGNORE INTO indexadores (nome, url, ativo) VALUES (?, ?, ?)",
                indexadores_padrao,
            )
        else:
            cursor.execute(
                "INSERT OR IGNORE INTO indexadores (nome, url, ativo) VALUES (?, ?, 1)",
                ("FenixFlix", Config.FENIXFLIX_URL),
            )
            cursor.execute(
                """
                UPDATE indexadores
                SET ativo = 1,
                    url = CASE WHEN url IS NULL OR TRIM(url) = '' THEN ? ELSE url END
                WHERE LOWER(nome) = 'fenixflix'
                """,
                (Config.FENIXFLIX_URL,),
            )

        conn.commit()
    logger.info("💾 Base de dados SQLite, Configurações e Tabela de Fila inicializadas.")


# --- CONFIGURAÇÕES ---
def obter_config(chave: str, padrao=None):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT valor FROM configuracoes WHERE chave = ? LIMIT 1", (chave,))
        row = cursor.fetchone()
        return row["valor"] if row and row["valor"] is not None else padrao


def salvar_config(chave: str, valor: str):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO configuracoes (chave, valor, atualizado_em)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(chave) DO UPDATE SET
                valor = excluded.valor,
                atualizado_em = CURRENT_TIMESTAMP
        """, (chave, str(valor)))
        conn.commit()


# --- MÍDIAS ---
def salvar_midia(media_id, tmdb_id, tipo, titulo, ano, qualidade, msg_id_telegram, caminho_strm, status='COMPLETED'):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR REPLACE INTO midias (media_id, tmdb_id, tipo, titulo, ano, qualidade, msg_id_telegram, caminho_strm, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (media_id, str(tmdb_id), tipo, titulo, ano, qualidade, str(msg_id_telegram), caminho_strm, status))
        conn.commit()


def obter_midia(media_id):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM midias WHERE media_id = ?", (media_id,))
        row = cursor.fetchone()
        return dict(row) if row else None


def listar_midias(tipo=None):
    with get_connection() as conn:
        cursor = conn.cursor()
        if tipo:
            cursor.execute("SELECT * FROM midias WHERE tipo = ? ORDER BY criado_em DESC", (tipo,))
        else:
            cursor.execute("SELECT * FROM midias ORDER BY criado_em DESC")
        rows = cursor.fetchall()
        return [dict(r) for r in rows]


def remover_midia(media_id):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT caminho_strm FROM midias WHERE media_id = ?", (media_id,))
        row = cursor.fetchone()
        if row and row["caminho_strm"] and os.path.exists(row["caminho_strm"]):
            try:
                os.remove(row["caminho_strm"])
                logger.info(f"🗑️ Arquivo físico apagado do disco: {row['caminho_strm']}")
            except Exception as e:
                logger.warning(f"⚠️ Não foi possível apagar o arquivo físico: {e}")

        cursor.execute("DELETE FROM midias WHERE media_id = ?", (media_id,))
        cursor.execute("DELETE FROM fila WHERE media_id = ?", (media_id,))
        conn.commit()


# --- MAPA DE MÍDIAS BAIXADAS E EM FILA ---
def obter_mapa_status_midias():
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT media_id FROM midias WHERE status = 'COMPLETED'")
        salvos = {row["media_id"]: "COMPLETED" for row in cursor.fetchall()}

        cursor.execute("SELECT media_id, status FROM fila")
        em_fila = {row["media_id"]: row["status"] for row in cursor.fetchall()}

        return {**em_fila, **salvos}


def media_existe_ou_na_fila(media_id):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM midias WHERE media_id = ? AND status = 'COMPLETED' LIMIT 1", (media_id,))
        if cursor.fetchone():
            return True

        cursor.execute(
            "SELECT 1 FROM fila WHERE media_id = ? AND status IN ('PENDING', 'PROCESSING', 'COMPLETED') LIMIT 1",
            (media_id,)
        )
        return cursor.fetchone() is not None


# --- FILA DE ESPERA ---
def adicionar_a_fila(media_id, tipo, tmdb_id, titulo, ano, qualidade, url_fonte, tmdb_info):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR REPLACE INTO fila (media_id, tipo, tmdb_id, titulo, ano, qualidade, url_fonte, tmdb_json, status, progresso_texto, erro_msg)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 'Aguardando na fila...', NULL)
        """, (media_id, tipo, str(tmdb_id), titulo, str(ano), qualidade, url_fonte, json.dumps(tmdb_info, ensure_ascii=False)))
        conn.commit()


def obter_proximo_fila():
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM fila WHERE status = 'PENDING' ORDER BY id ASC LIMIT 1")
        row = cursor.fetchone()
        if row:
            d = dict(row)
            d['tmdb_info'] = json.loads(d['tmdb_json']) if d.get('tmdb_json') else {}
            return d
        return None


def reivindicar_proximo_fila():
    """Reivindica atomicamente o próximo item PENDING apenas se não houver nenhum PROCESSING."""
    conn = get_connection()
    try:
        conn.isolation_level = None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute("SELECT COUNT(*) FROM fila WHERE status = 'PROCESSING'")
        if cursor.fetchone()[0] > 0:
            cursor.execute("ROLLBACK")
            return None

        cursor.execute("SELECT * FROM fila WHERE status = 'PENDING' ORDER BY id ASC LIMIT 1")
        row = cursor.fetchone()
        if not row:
            cursor.execute("ROLLBACK")
            return None

        cursor.execute(
            "UPDATE fila SET status = 'PROCESSING', progresso_texto = '⏳ Iniciando processamento...', erro_msg = NULL WHERE id = ?",
            (row["id"],),
        )
        cursor.execute("COMMIT")
        d = dict(row)
        d["status"] = "PROCESSING"
        d["tmdb_info"] = json.loads(d["tmdb_json"]) if d.get("tmdb_json") else {}
        return d
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def recuperar_fila_travada_startup():
    """Recupera registros órfãos em PROCESSING após crash/reinício do serviço."""
    recuperados_concluidos = 0
    reenfileirados = 0
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, media_id, titulo FROM fila WHERE status = 'PROCESSING'")
        orfaos = cursor.fetchall()
        for row in orfaos:
            item_id = row["id"]
            media_id = row["media_id"]
            cursor.execute(
                "SELECT caminho_strm, status FROM midias WHERE media_id = ? LIMIT 1",
                (media_id,),
            )
            midia = cursor.fetchone()
            strm_valido = (
                midia is not None
                and midia["status"] == "COMPLETED"
                and midia["caminho_strm"]
                and os.path.exists(midia["caminho_strm"])
                and os.path.getsize(midia["caminho_strm"]) > 0
            )
            if strm_valido:
                cursor.execute(
                    "UPDATE fila SET status = 'COMPLETED', progresso_texto = '✅ Concluído (recuperado após reinício)', erro_msg = NULL WHERE id = ?",
                    (item_id,),
                )
                recuperados_concluidos += 1
            else:
                cursor.execute(
                    "UPDATE fila SET status = 'PENDING', progresso_texto = '🔄 Reenfileirado após reinício do serviço', erro_msg = NULL WHERE id = ?",
                    (item_id,),
                )
                reenfileirados += 1
        conn.commit()

    if recuperados_concluidos or reenfileirados:
        logger.warning(
            f"🧹 Recuperação de fila no startup: {recuperados_concluidos} concluído(s), {reenfileirados} reenfileirado(s) de PROCESSING."
        )
    return {"concluidos": recuperados_concluidos, "reenfileirados": reenfileirados}


def atualizar_status_fila(item_id, status, progresso_texto=None, erro_msg=None):
    agora = time.monotonic()
    with _PROGRESSO_LOCK:
        anterior = _PROGRESSO_THROTTLE.get(item_id)
        if (
            status == "PROCESSING"
            and erro_msg is None
            and anterior is not None
            and anterior[1] == "PROCESSING"
            and (agora - anterior[0]) < PROGRESSO_THROTTLE_SEGUNDOS
        ):
            return
        if status == "PROCESSING":
            _PROGRESSO_THROTTLE[item_id] = (agora, status, progresso_texto)
        else:
            _PROGRESSO_THROTTLE.pop(item_id, None)

    with get_connection() as conn:
        cursor = conn.cursor()
        if progresso_texto and erro_msg:
            cursor.execute("UPDATE fila SET status = ?, progresso_texto = ?, erro_msg = ? WHERE id = ?", (status, progresso_texto, erro_msg, item_id))
        elif progresso_texto:
            cursor.execute("UPDATE fila SET status = ?, progresso_texto = ? WHERE id = ?", (status, progresso_texto, item_id))
        elif erro_msg:
            cursor.execute("UPDATE fila SET status = ?, erro_msg = ? WHERE id = ?", (status, erro_msg, item_id))
        else:
            cursor.execute("UPDATE fila SET status = ? WHERE id = ?", (status, item_id))
        conn.commit()


def listar_fila():
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM fila ORDER BY id DESC")
        rows = cursor.fetchall()
        return [dict(r) for r in rows]


def remover_item_fila(item_id):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM fila WHERE id = ?", (item_id,))
        conn.commit()


def resetar_item_fila(item_id):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE fila SET status = 'PENDING', progresso_texto = 'Aguardando na fila...', erro_msg = NULL WHERE id = ?", (item_id,))
        conn.commit()


# --- INDEXADORES ---
def carregar_indexadores():
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT nome, url FROM indexadores WHERE ativo = 1")
        rows = cursor.fetchall()
        return [dict(r) for r in rows]


def atualizar_url_indexador(nome: str, url: str, ativo: int = 1):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO indexadores (nome, url, ativo)
            VALUES (?, ?, ?)
            ON CONFLICT(nome) DO UPDATE SET
                url = excluded.url,
                ativo = excluded.ativo
        """, (nome, url, int(ativo)))
        conn.commit()


def listar_todos_indexadores():
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM indexadores")
        rows = cursor.fetchall()
        return [dict(r) for r in rows]


def alternar_status_indexador(idx_id):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE indexadores SET ativo = CASE WHEN ativo = 1 THEN 0 ELSE 1 END WHERE id = ?", (idx_id,))
        conn.commit()
