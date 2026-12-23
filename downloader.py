import os
import re
import ssl
import time
import math
import asyncio
import requests
import aiohttp
from urllib.parse import urlparse, urlunparse, urljoin, quote
from telethon import helpers
from telethon.errors import FloodWaitError
from telethon.tl.functions.upload import SaveBigFilePartRequest, SaveFilePartRequest
from telethon.tl.types import InputFileBig, InputFile

from config import Config
from logger import logger
from database import (
    salvar_midia,
    carregar_indexadores,
    obter_config,
    adicionar_a_fila,
    media_existe_ou_na_fila,
)
from telegram_client import client

LIMITE_PARTE_BYTES = int(1.8 * 1024 * 1024 * 1024)
PART_SIZE_KB_PADRAO = 512
TAMANHO_PARTE_TELEGRAM_BYTES = PART_SIZE_KB_PADRAO * 1024  # 524288 bytes (máximo seguro MTProto)
MAX_MTPROTO_PAYLOAD_BYTES = 1048576  # Limite rígido de 1 MB por frame MTProto no Telethon

VIDEO_MAGIC_BYTES = [
    b'\x00\x00\x00\x18ftyp', b'\x00\x00\x00\x20ftyp', b'\x00\x00\x00\x1cftyp',
    b'\x00\x00\x00\x14ftyp', b'\x1a\x45\xdf\xa3', b'RIFF'
]

HEADERS_BROWSER = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "*/*",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    "Connection": "keep-alive"
}


def normalizar_url_nextcloud(url: str) -> str:
    u = str(url or "").strip()
    if not u.startswith(("http://", "https://")):
        return u

    parsed = urlparse(u)
    path = parsed.path.rstrip("/")

    if re.search(r"(/index\.php)?/s/[^/]+$", path) and not path.endswith("/download"):
        path = path + "/download"
        return urlunparse(parsed._replace(path=path, query=""))

    if "/remote.php/dav/" in path and "download" not in (parsed.query or "").lower():
        sep = "&" if parsed.query else ""
        return u + f"{sep}download=1"

    return u


def _precisa_ignorar_ssl(url: str) -> bool:
    u = str(url or "").lower()
    return ("163.176.54.117" in u) or ("/s/" in u and u.startswith("https://"))


def _criar_connector(url: str) -> aiohttp.TCPConnector:
    if _precisa_ignorar_ssl(url):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return aiohttp.TCPConnector(ssl=ctx)
    return aiohttp.TCPConnector()


def normalizar_url_base_addon(url_base: str) -> str:
    u = str(url_base or "").strip()
    if not u:
        return ""
    if u.startswith("stremio://"):
        u = "https://" + u[len("stremio://"):]
    if u.endswith("/manifest.json"):
        u = u[:-len("/manifest.json")]
    if u.endswith("/configure"):
        u = u[:-len("/configure")]
    return u.rstrip("/")


def obter_url_froststream_ativa() -> str:
    salva = normalizar_url_base_addon(obter_config("froststream_url", "") or "")
    if salva:
        return salva
    return normalizar_url_base_addon(Config.FROSTSTREAM_URL)


def parse_intervalo_temporadas(texto_raw) -> list:
    if isinstance(texto_raw, list):
        nums = [max(1, int(x)) for x in texto_raw if str(x).strip().isdigit()]
        return sorted(set(nums)) or [1]

    txt = str(texto_raw or "").strip()
    if not txt:
        return [1]

    m = re.match(r"^\s*(\d+)\s*(?:-|\.\.|a|até|to)\s*(\d+)\s*$", txt, flags=re.IGNORECASE)
    if m:
        inicio, fim = max(1, int(m.group(1))), max(1, int(m.group(2)))
        if fim < inicio:
            inicio, fim = fim, inicio
        return list(range(inicio, fim + 1))

    nums = [max(1, int(n)) for n in re.findall(r"\d+", txt)]
    if len(nums) >= 2 and ("-" in txt or "a" in txt.lower() or "até" in txt.lower()):
        inicio, fim = nums[0], nums[1]
        if fim < inicio:
            inicio, fim = fim, inicio
        return list(range(inicio, fim + 1))

    return sorted(set(nums)) or [1]


def e_dublado_texto(texto: str) -> bool:
    t = str(texto or "").upper()
    if "LEGENDADO" in t and not any(k in t for k in ("DUBLADO", "PORTUGU", "PT-BR", "PT/BR", "PTBR", "🇧🇷")):
        return False
    padroes_pt = [
        r"\bDUBLADO\b", r"\bDUB\b", r"\bPORTUGU[EÊ]S\b",
        r"\bPT-BR\b", r"\bPT/BR\b", r"\bPTBR\b",
        r"🇧🇷\s*DUBLADO", r"🌐\s*PORTUGU",
    ]
    return any(re.search(p, t) for p in padroes_pt)


def extrair_info_stream(s: dict) -> str:
    title = str(s.get("title", "") or "")
    name = str(s.get("name", "") or "")
    desc = str(s.get("description", "") or "")
    texto_full = f"{title} {name} {desc}".lower()

    tem_pt = any(termo in texto_full for termo in [
        "português", "portugues", "pt-br", "pt/br", "ptbr",
        "dub", "dublado", "dual", "nacional", "🇧🇷"
    ])
    apenas_leg = ("legendado" in texto_full or "subtitled" in texto_full) and not tem_pt

    if tem_pt:
        audio = "DUBLADO 🇧🇷"
    elif apenas_leg:
        audio = "LEGENDADO 🔤"
    else:
        audio = "ORIGINAL 🌐"

    if "4k" in texto_full or "2160p" in texto_full:
        qualidade = "4K 🌟"
    elif "1080p" in texto_full or "fhd" in texto_full:
        qualidade = "1080p FHD 🎬"
    elif "720p" in texto_full or "hd" in texto_full:
        qualidade = "720p HD ⚡"
    else:
        qualidade = "1080p FHD 🎬"

    servidor = ""
    for srv in ["azure", "argon", "atlas", "fenix", "froststream", "astra", "neon", "carbon", "fast", "s3", "torrentio", "myembed", "prism", "nower"]:
        if srv in texto_full:
            servidor = f" [{srv.capitalize()}]"
            break

    return f"{qualidade} ({audio}){servidor}"


def limpar_nome(nome: str) -> str:
    return re.sub(r'[\\/*?:"<>|]', "", str(nome)).strip()


def montar_headers_stream(headers_extra: dict = None) -> dict:
    headers = dict(HEADERS_BROWSER)
    if isinstance(headers_extra, dict):
        for k, v in headers_extra.items():
            if k and v:
                headers[str(k)] = str(v)
    return headers


async def resolver_url_direta_async(url_original: str, headers_extra: dict = None) -> str:
    if not url_original:
        return url_original

    url_atual = normalizar_url_nextcloud(str(url_original).strip())

    if "urltech.gy" in url_atual:
        match = re.search(r'/(\d+\.mp4)', url_atual)
        if match:
            id_mp4 = match.group(1)
            url_s3 = f"http://89.222.120.130:34871/s3v3/0-uncategorized/{id_mp4}"
            logger.info(f"⚡ Bypass aplicado: {url_atual} -> {url_s3}")
            return url_s3

    if "89.222.120.130" in url_atual:
        return url_atual

    headers = montar_headers_stream(headers_extra)

    try:
        timeout = aiohttp.ClientTimeout(total=18, connect=8)
        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            for _ in range(6):
                async with session.get(
                    url_atual,
                    allow_redirects=False,
                    ssl=False if _precisa_ignorar_ssl(url_atual) else True
                ) as r_redir:
                    if r_redir.status in (301, 302, 303, 307, 308):
                        loc = (r_redir.headers.get("Location") or "").strip()
                        if not loc:
                            break
                        prox = urljoin(url_atual, loc)
                        logger.info(f"↪️ Redirect resolvido ({r_redir.status}): {url_atual} -> {prox}")
                        url_atual = prox
                        continue

                    if r_redir.status >= 400:
                        logger.warning(f"⚠️ URL retornou HTTP {r_redir.status} na resolução: {url_atual}")
                        break

                    ctype = (r_redir.headers.get("Content-Type") or "").lower()
                    if "text/html" in ctype:
                        trecho = (await r_redir.text())[:400].lower()
                        if any(p in trecho for p in ["shield", "acesso negado", "transmissão protegida", "<html"]):
                            logger.warning(f"⚠️ Página HTML/Shield detectada em: {url_atual}")
                            return ""
                    break
    except Exception as e:
        logger.warning(f"⚠️ Resolução de URL padrão mantida: {e}")

    return url_atual


def ordenar_fontes(resultados: list) -> list:
    def calcular_peso(fonte: dict) -> int:
        score = 0
        idx = str(fonte.get("indexador", "") or "").lower()
        qualidade = str(fonte.get("qualidade", "") or "").lower()
        url = str(fonte.get("url", "") or "").lower()
        texto = f"{idx} {qualidade} {url}"

        if any(t in texto for t in ["dublado", "português", "portugues", "pt-br", "ptbr", "🇧🇷"]):
            score += 200
        elif "legendado" in texto and "dublado" not in texto:
            score -= 60

        if "fenixflix" in texto or "fenix" in idx:
            score += 150
        elif "froststream" in texto or "frost" in idx:
            score += 40

        if "azure" in texto:
            score += 65
        elif "argon" in texto:
            score += 60
        elif "atlas" in texto:
            score += 50
        elif "neon" in texto:
            score += 35
        elif "carbon" in texto:
            score += 20
        elif "astra" in texto:
            score += 10

        if "1080p" in qualidade or "fhd" in qualidade:
            score += 8
        elif "720p" in qualidade:
            score += 4

        return score

    return sorted(resultados, key=calcular_peso, reverse=True)


async def consultar_indexador_unico(session: aiohttp.ClientSession, idx: dict, tipo: str, imdb_id: str, season: int = None, episode: int = None) -> list:
    base_url = normalizar_url_base_addon(idx.get("url", ""))
    if not base_url:
        return []

    nome_idx = str(idx.get("nome", "Addon") or "Addon")
    host_idx = urlparse(base_url).netloc or "desconhecido"
    url = (
        f"{base_url}/stream/movie/{imdb_id}.json"
        if tipo == "movie"
        else f"{base_url}/stream/series/{imdb_id}:{season}:{episode}.json"
    )
    resultados_idx = []
    try:
        timeout = aiohttp.ClientTimeout(total=8.0, connect=4.0)
        async with session.get(url, timeout=timeout) as res:
            if res.status == 200:
                data = await res.json(content_type=None)
                if isinstance(data, dict) and data.get("error"):
                    logger.warning(f"⚠️ Indexador '{nome_idx}' ({host_idx}) retornou erro: {data.get('error')}")
                    return []
                streams = data.get("streams", []) if isinstance(data, dict) else []
                for s in streams:
                    if not isinstance(s, dict):
                        continue
                    url_stream = s.get("url")
                    if isinstance(url_stream, str) and url_stream.startswith("http"):
                        qualidade_info = extrair_info_stream(s)
                        item_fonte = {
                            "indexador": nome_idx,
                            "qualidade": qualidade_info,
                            "url": url_stream
                        }
                        if isinstance(s.get("headers"), dict) and s.get("headers"):
                            item_fonte["headers"] = s["headers"]
                        resultados_idx.append(item_fonte)
                logger.info(f"🔎 [{nome_idx}] ({host_idx}) {len(resultados_idx)} fonte(s) para {imdb_id}")
            elif res.status in (403, 429, 503):
                srv = res.headers.get("Server", "")
                cf_ray = res.headers.get("CF-RAY") or res.headers.get("cf-mitigated")
                bloqueio = "Cloudflare/WAF" if (cf_ray or "cloudflare" in srv.lower()) else f"HTTP {res.status}"
                logger.warning(f"🚫 Indexador '{nome_idx}' ({host_idx}) bloqueado/limitado ({bloqueio}, HTTP {res.status}).")
            else:
                logger.warning(f"⚠️ Indexador '{nome_idx}' ({host_idx}) retornou HTTP {res.status}")
    except asyncio.TimeoutError:
        logger.warning(f"⏱️ Indexador '{nome_idx}' ({host_idx}) timeout ao consultar {imdb_id}.")
    except Exception as e:
        logger.warning(f"⚠️ Indexador '{nome_idx}' ({host_idx}) falha de rede/consulta: {type(e).__name__}: {e}")

    return resultados_idx


async def buscar_fontes_indexadores(tipo: str, imdb_id: str, season: int = None, episode: int = None):
    indexadores_ativos = list(carregar_indexadores() or [])
    tem_fenix = any(
        "fenix" in str(i.get("nome", "")).lower() or "fenix" in str(i.get("url", "")).lower()
        for i in indexadores_ativos
    )
    if not tem_fenix and getattr(Config, "FENIXFLIX_URL", ""):
        indexadores_ativos.insert(0, {"nome": "FenixFlix", "url": Config.FENIXFLIX_URL})

    indexadores_ativos.sort(
        key=lambda i: 0 if ("fenix" in str(i.get("nome", "")).lower()) else (2 if "frost" in str(i.get("nome", "")).lower() else 1)
    )

    resultados = []
    async with aiohttp.ClientSession(headers=HEADERS_BROWSER) as session:
        if indexadores_ativos:
            tarefas = [
                consultar_indexador_unico(session, idx, tipo, imdb_id, season, episode)
                for idx in indexadores_ativos
            ]
            respostas = await asyncio.gather(*tarefas)
            for lista_fonte in respostas:
                resultados.extend(lista_fonte)

        if not resultados:
            ja_consultou_frost = any(
                "frost" in str(i.get("nome", "")).lower() or "froststream" in str(i.get("url", "")).lower()
                for i in indexadores_ativos
            )
            url_frost = obter_url_froststream_ativa()
            if url_frost and not ja_consultou_frost:
                logger.info("🛟 Nenhuma fonte nos indexadores principais; tentando fallback opcional FrostStream...")
                resultados.extend(
                    await consultar_indexador_unico(
                        session,
                        {"nome": "FrostStream", "url": url_frost},
                        tipo,
                        imdb_id,
                        season,
                        episode,
                    )
                )

    return ordenar_fontes(resultados)


async def coletar_e_enfileirar_temporadas_async(
    tmdb_id: str,
    temporadas_raw,
    ep_inicio: int = 1,
    apenas_dublado: bool = True,
    addon_url_override: str = "",
    progress_cb=None,
) -> dict:
    if not Config.TMDB_API_KEY:
        raise RuntimeError("TMDB_API_KEY não configurada no servidor.")

    base_addon = normalizar_url_base_addon(addon_url_override) or obter_url_froststream_ativa()
    if not base_addon:
        raise RuntimeError("Link do FrostStream não configurado.")

    temporadas = parse_intervalo_temporadas(temporadas_raw)
    ep_inicio = max(1, int(ep_inicio or 1))

    async with aiohttp.ClientSession(headers=HEADERS_BROWSER) as session:
        url_tv = (
            f"https://api.themoviedb.org/3/tv/{quote(str(tmdb_id))}"
            f"?api_key={quote(Config.TMDB_API_KEY)}&language=pt-BR&append_to_response=external_ids"
        )
        async with session.get(url_tv, timeout=aiohttp.ClientTimeout(total=12)) as r_tv:
            if r_tv.status != 200:
                raise RuntimeError(f"Falha ao consultar série no TMDB (HTTP {r_tv.status}).")
            detalhes = await r_tv.json()

        titulo = limpar_nome(detalhes.get("name") or f"Serie {tmdb_id}") or f"Serie {tmdb_id}"
        ano = str(detalhes.get("first_air_date") or "0000")[:4] or "0000"
        imdb_id = str((detalhes.get("external_ids") or {}).get("imdb_id") or "").strip()
        if not imdb_id:
            raise RuntimeError(f"TMDB não retornou IMDb ID para '{titulo}'.")

        adicionados = 0
        pulados_existentes = 0
        pulados_sem_fonte = 0
        erros = []

        for season in temporadas:
            url_s = (
                f"https://api.themoviedb.org/3/tv/{quote(str(tmdb_id))}/season/{int(season)}"
                f"?api_key={quote(Config.TMDB_API_KEY)}&language=pt-BR"
            )
            episodios = []
            try:
                async with session.get(url_s, timeout=aiohttp.ClientTimeout(total=12)) as r_s:
                    if r_s.status == 200:
                        s_json = await r_s.json()
                        episodios = s_json.get("episodes") or []
            except Exception as e:
                erros.append(f"T{season:02d}: {e}")

            for ep in episodios:
                ep_num = int(ep.get("episode_number", 0))
                if ep_num < ep_inicio:
                    continue

                media_id = f"tv_{tmdb_id}_s{season:02d}e{ep_num:02d}"
                if media_existe_ou_na_fila(media_id):
                    pulados_existentes += 1
                    continue

                if progress_cb:
                    progress_cb(f"{titulo} S{season:02d}E{ep_num:02d}")

                try:
                    fontes = await consultar_indexador_unico(
                        session,
                        {"nome": "FrostStream", "url": base_addon},
                        "series",
                        imdb_id,
                        season,
                        ep_num,
                    )
                    fontes = ordenar_fontes(fontes)
                    if apenas_dublado:
                        candidatos = [f for f in fontes if e_dublado_texto(f.get("qualidade", ""))]
                    else:
                        candidatos = fontes

                    if not candidatos:
                        pulados_sem_fonte += 1
                        continue

                    escolhido = candidatos[0]
                    url_primaria = escolhido["url"]
                    url_resolvida = await resolver_url_direta_async(url_primaria, escolhido.get("headers"))
                    url_final = url_resolvida or url_primaria

                    tmdb_info_ep = {
                        **detalhes,
                        "id": str(tmdb_id),
                        "name": titulo,
                        "season_number": season,
                        "episode_number": ep_num,
                    }
                    if escolhido.get("headers"):
                        tmdb_info_ep["headers_extra"] = escolhido["headers"]

                    adicionar_a_fila(
                        media_id=media_id,
                        tipo="series",
                        tmdb_id=str(tmdb_id),
                        titulo=f"{titulo} S{season:02d}E{ep_num:02d}",
                        ano=ano,
                        qualidade=escolhido["qualidade"],
                        url_fonte=url_final,
                        tmdb_info=tmdb_info_ep,
                    )
                    adicionados += 1
                    await asyncio.sleep(0.35)
                except Exception as e:
                    erros.append(f"S{season:02d}E{ep_num:02d}: {e}")

    return {
        "titulo": titulo,
        "tmdb_id": str(tmdb_id),
        "temporadas": temporadas,
        "adicionados": adicionados,
        "pulados_existentes": pulados_existentes,
        "pulados_sem_fonte": pulados_sem_fonte,
        "erros": erros,
    }


async def _tentar_fonte_alternativa_vps(url_atual: str, tipo: str, tmdb_info: dict):
    tmdb_id = tmdb_info.get("id")
    if not tmdb_id or not Config.TMDB_API_KEY:
        return None, None

    rota_tmdb = "movie" if tipo == "movie" else "tv"
    url_tmdb = f"https://api.themoviedb.org/3/{rota_tmdb}/{tmdb_id}?api_key={Config.TMDB_API_KEY}&language=pt-BR&append_to_response=external_ids"
    try:
        resp = requests.get(url_tmdb, timeout=8).json()
        imdb_id = (resp.get("external_ids") or {}).get("imdb_id") or resp.get("imdb_id")
    except Exception:
        imdb_id = None

    if not imdb_id:
        return None, None

    season = int(tmdb_info.get("season_number", 1)) if tipo != "movie" else None
    episode = int(tmdb_info.get("episode_number", 1)) if tipo != "movie" else None

    fontes = await buscar_fontes_indexadores(tipo, imdb_id, season, episode)
    for f in fontes:
        nova_url = f.get("url")
        if nova_url and nova_url != url_atual:
            return nova_url, f.get("headers")
    return None, None


async def atualizar_jellyfin_async():
    if not Config.JELLYFIN_API_KEY:
        return False
    try:
        url = f"{Config.JELLYFIN_URL}/Library/Refresh?api_key={Config.JELLYFIN_API_KEY}"
        async with aiohttp.ClientSession() as session:
            async with session.post(url, timeout=aiohttp.ClientTimeout(total=5)) as res:
                return res.status in [200, 204]
    except Exception as e:
        logger.error(f"❌ Erro ao atualizar biblioteca do Jellyfin: {e}")
        return False


async def dividir_arquivo_binario_async(caminho_arquivo: str, tamanho_max_bytes: int = LIMITE_PARTE_BYTES) -> list:
    tamanho_total = os.path.getsize(caminho_arquivo)
    if tamanho_total <= tamanho_max_bytes:
        return [caminho_arquivo]

    logger.info(f"✂️ Ficheiro de {tamanho_total / (1024**3):.2f} GB. Divisão binária em blocos de 1.8 GB...")
    partes_criadas = []
    base_dir, file_name = os.path.split(caminho_arquivo)
    name, ext = os.path.splitext(file_name)

    parte_idx = 1
    with open(caminho_arquivo, 'rb') as f_in:
        while True:
            chunk_data = f_in.read(tamanho_max_bytes)
            if not chunk_data:
                break
            caminho_parte = os.path.join(base_dir, f"{name}.part{parte_idx}{ext}")
            with open(caminho_parte, 'wb') as f_out:
                f_out.write(chunk_data)
            partes_criadas.append(caminho_parte)
            parte_idx += 1
            await asyncio.sleep(0)

    return partes_criadas


async def upload_paralelo_telegram(caminho_arquivo: str, progress_callback=None, max_workers: int = 3):
    tamanho_total = os.path.getsize(caminho_arquivo)
    tamanho_parte = TAMANHO_PARTE_TELEGRAM_BYTES
    total_partes = math.ceil(tamanho_total / tamanho_parte)
    usar_big_file = tamanho_total > (10 * 1024 * 1024)
    workers_efetivos = min(max(1, int(max_workers or 3)), 3)
    semaforo = asyncio.Semaphore(workers_efetivos)
    bytes_enviados = 0
    lock = asyncio.Lock()
    t_inicio = time.monotonic()

    try:
        file_id = helpers.generate_random_long()
        fila_partes = asyncio.Queue()
        for i in range(total_partes):
            await fila_partes.put(i)

        async def worker():
            nonlocal bytes_enviados
            with open(caminho_arquivo, 'rb') as f:
                while True:
                    try:
                        idx_parte = fila_partes.get_nowait()
                    except asyncio.QueueEmpty:
                        break

                    try:
                        f.seek(idx_parte * tamanho_parte)
                        chunk = f.read(tamanho_parte)
                        if not chunk:
                            continue

                        if usar_big_file:
                            req = SaveBigFilePartRequest(
                                file_id=file_id,
                                file_part=idx_parte,
                                file_total_parts=total_partes,
                                bytes=chunk,
                            )
                        else:
                            req = SaveFilePartRequest(
                                file_id=file_id,
                                file_part=idx_parte,
                                bytes=chunk,
                            )

                        payload_len = len(bytes(req))
                        if payload_len > MAX_MTPROTO_PAYLOAD_BYTES:
                            raise ValueError(
                                f"Payload MTProto excede limite seguro ({payload_len} > {MAX_MTPROTO_PAYLOAD_BYTES} bytes)."
                            )

                        ultimo_erro = None
                        for tentativa in range(1, 4):
                            try:
                                async with semaforo:
                                    await asyncio.wait_for(client(req), timeout=60.0)
                                ultimo_erro = None
                                break
                            except FloodWaitError as fw:
                                ultimo_erro = fw
                                espera = min(int(getattr(fw, "seconds", 5)) + 1, 30)
                                logger.warning(f"⏳ FloodWait no upload Telegram (parte {idx_parte + 1}/{total_partes}); aguardando {espera}s...")
                                await asyncio.sleep(espera)
                            except (asyncio.TimeoutError, OSError, ConnectionError) as err_part:
                                ultimo_erro = err_part
                                logger.warning(f"⚠️ Falha transitória na parte {idx_parte + 1}/{total_partes} (tentativa {tentativa}/3): {type(err_part).__name__}")
                                await asyncio.sleep(1.5 * tentativa)

                        if ultimo_erro is not None:
                            raise ultimo_erro

                        async with lock:
                            bytes_enviados += len(chunk)
                            if progress_callback:
                                progress_callback(bytes_enviados, tamanho_total)
                    finally:
                        fila_partes.task_done()

                    await asyncio.sleep(0)

        workers = [asyncio.create_task(worker()) for _ in range(workers_efetivos)]
        await asyncio.gather(*workers)

        duracao = time.monotonic() - t_inicio
        mb = tamanho_total / (1024 * 1024)
        vel = mb / duracao if duracao > 0 else 0.0
        logger.info(f"📤 [ETAPA 3/3] upload_telegram paralelo concluído: {mb:.1f} MB em {duracao:.1f}s ({vel:.2f} MB/s, {PART_SIZE_KB_PADRAO} KB/parte, {workers_efetivos} workers)")
        if usar_big_file:
            return InputFileBig(id=file_id, parts=total_partes, name=os.path.basename(caminho_arquivo))
        return InputFile(id=file_id, parts=total_partes, name=os.path.basename(caminho_arquivo), md5_checksum='')
    except Exception as e:
        pct_falha = (bytes_enviados / tamanho_total * 100) if tamanho_total > 0 else 0.0
        timeout_fallback = max(300.0, min(1800.0, tamanho_total / (256 * 1024)))
        logger.warning(
            f"⚠️ Upload paralelo falhou aos {pct_falha:.1f}% ({type(e).__name__}: {e}). "
            f"Alternando para upload padrão ({PART_SIZE_KB_PADRAO} KB/parte, timeout={int(timeout_fallback)}s)..."
        )
        try:
            return await asyncio.wait_for(
                client.upload_file(caminho_arquivo, progress_callback=progress_callback, part_size_kb=PART_SIZE_KB_PADRAO),
                timeout=timeout_fallback,
            )
        except Exception as e_fallback:
            raise RuntimeError(
                f"Falha no upload para o Telegram (paralelo aos {pct_falha:.1f}% e fallback): {type(e_fallback).__name__}: {e_fallback}"
            ) from e_fallback


async def processar_e_hospedar_midia(url_fonte: str, tipo: str, tmdb_info: dict, qualidade: str, progress_callback=None, headers_extra: dict = None):
    if tipo == "movie":
        nome_limpo = limpar_nome(tmdb_info.get("title", "Filme"))
        ano = str(tmdb_info.get("release_date", "0000"))[:4]
        nome_slug = re.sub(r'\W+', '_', nome_limpo).lower()
        media_id = f"movie_{tmdb_info.get('id')}_{nome_slug}_{ano}"
        nome_base = f"{nome_limpo} ({ano})"
        pasta_dest = os.path.join(Config.PASTA_MEDIA, "FILMES", nome_base)
    else:
        nome_limpo = limpar_nome(tmdb_info.get("name", "Serie"))
        season_num = int(tmdb_info.get("season_number", 1))
        ep_num = int(tmdb_info.get("episode_number", 1))
        media_id = f"tv_{tmdb_info.get('id')}_s{season_num:02d}e{ep_num:02d}"
        nome_base = f"{nome_limpo} S{season_num:02d}E{ep_num:02d}"
        pasta_dest = os.path.join(Config.PASTA_MEDIA, "SERIES", nome_limpo, f"Season {season_num:02d}")

    os.makedirs(pasta_dest, exist_ok=True)
    caminho_strm = os.path.join(pasta_dest, f"{nome_base}.strm")
    if os.path.exists(caminho_strm) and os.path.getsize(caminho_strm) > 0:
        logger.info(f"⏭️ {nome_base} já possui .strm ativo, ignorando reprocessamento.")
        return True, nome_base, caminho_strm

    caminho_temp = os.path.join(pasta_dest, f"{nome_base}_temp.mp4")
    partes_divididas = []

    try:
        headers_efetivos = headers_extra or (tmdb_info.get("headers_extra") if isinstance(tmdb_info, dict) else None)
        url_final = await resolver_url_direta_async(url_fonte, headers_extra=headers_efetivos)
        if not url_final:
            raise ValueError("URL de origem indisponível ou bloqueada após resolução.")
        headers_download = montar_headers_stream(headers_efetivos)

        t_dl_etapa = time.monotonic()
        logger.info(f"⬇️ [ETAPA 1/3] Download iniciado: {nome_base}")
        if progress_callback:
            progress_callback("⏳ **A verificar disponibilidade da mídia...**")

        downloaded_bytes = 0
        total_bytes = 0
        try:
            timeout_cfg = aiohttp.ClientTimeout(total=None, connect=30, sock_connect=30, sock_read=30)
            session = aiohttp.ClientSession(
                headers=headers_download,
                timeout=timeout_cfg,
                connector=_criar_connector(url_final)
            )
            try:
                resp_ctx = session.get(url_final, allow_redirects=True)
                r = await resp_ctx.__aenter__()

                if r.status in (401, 403) and "/s/" not in url_final:
                    await resp_ctx.__aexit__(None, None, None)
                    alt_url, alt_headers = await _tentar_fonte_alternativa_vps(url_final, tipo, tmdb_info or {})
                    if alt_url:
                        url_final = await resolver_url_direta_async(alt_url, headers_extra=alt_headers)
                        headers_download = montar_headers_stream(alt_headers)
                        await session.close()
                        session = aiohttp.ClientSession(
                            headers=headers_download,
                            timeout=timeout_cfg,
                            connector=_criar_connector(url_final)
                        )
                        resp_ctx = session.get(url_final, allow_redirects=True)
                        r = await resp_ctx.__aenter__()

                try:
                    if r.status not in (200, 206):
                        raise ValueError(f"O servidor da fonte retornou HTTP {r.status}.")

                    content_type = r.headers.get('Content-Type', '').lower()
                    if 'html' in content_type or 'text' in content_type:
                        raise ValueError("A URL retornou uma página Web em vez de um arquivo de vídeo.")

                    total_length = r.headers.get('Content-Length')
                    total_bytes = int(total_length) if total_length and total_length.isdigit() else 0

                    downloaded_bytes = 0
                    dl_start_time = time.time()
                    last_dl_log_time = dl_start_time
                    last_dl_tg_time = dl_start_time

                    with open(caminho_temp, 'wb') as f:
                        header_bytes = b""
                        async for chunk in r.content.iter_chunked(2 * 1024 * 1024):
                            if chunk:
                                if len(header_bytes) < 64:
                                    header_bytes += chunk[:64]
                                    is_valid_video = any(magic in header_bytes for magic in VIDEO_MAGIC_BYTES)
                                    if not is_valid_video and len(header_bytes) >= 32:
                                        raise ValueError("O arquivo do servidor de origem não é um vídeo válido.")

                                downloaded_bytes += len(chunk)
                                f.write(chunk)
                                await asyncio.sleep(0)

                                now = time.time()
                                if now - last_dl_log_time >= 2.0 or (total_bytes > 0 and downloaded_bytes == total_bytes):
                                    elapsed = now - dl_start_time
                                    speed = (downloaded_bytes / (1024 * 1024)) / elapsed if elapsed > 0 else 0
                                    dl_mb = downloaded_bytes / (1024 * 1024)
                                    if total_bytes > 0:
                                        total_mb = total_bytes / (1024 * 1024)
                                        pct = (downloaded_bytes / total_bytes) * 100
                                        if progress_callback and (now - last_dl_tg_time >= 5.0):
                                            progress_callback(f"⏳ **A transferir mídia...**\n📊 `{pct:.1f}%` ({dl_mb:.1f}/{total_mb:.1f} MB) à `{speed:.1f} MB/s`")
                                            last_dl_tg_time = now
                                    last_dl_log_time = now
                finally:
                    try:
                        await asyncio.wait_for(resp_ctx.__aexit__(None, None, None), timeout=10.0)
                    except Exception:
                        pass
            finally:
                try:
                    await asyncio.wait_for(session.close(), timeout=10.0)
                except Exception:
                    pass
        except asyncio.TimeoutError:
            pct_dl = (downloaded_bytes / total_bytes * 100) if total_bytes > 0 else 0.0
            raise ValueError(f"Timeout de leitura (sock_read=30s) no download aos {pct_dl:.1f}% ({downloaded_bytes / (1024*1024):.1f} MB).")
        except Exception as err:
            pct_dl = (downloaded_bytes / total_bytes * 100) if total_bytes > 0 else 0.0
            sufixo_pct = f" aos {pct_dl:.1f}%" if total_bytes > 0 and downloaded_bytes > 0 else ""
            raise ValueError(f"Falha na conexão de download assíncrono{sufixo_pct}: {err}")

        dl_dur = time.monotonic() - t_dl_etapa
        dl_mb_final = os.path.getsize(caminho_temp) / (1024 * 1024) if os.path.exists(caminho_temp) else 0.0
        dl_vel = dl_mb_final / dl_dur if dl_dur > 0 else 0.0
        logger.info(f"✅ [ETAPA 1/3] Download concluído: {nome_base} ({dl_mb_final:.1f} MB em {dl_dur:.1f}s, {dl_vel:.2f} MB/s)")

        if not os.path.exists(caminho_temp) or os.path.getsize(caminho_temp) < 3000000:
            raise ValueError("O ficheiro baixado é demasiado pequeno ou ficou incompleto.")

        t_split_etapa = time.monotonic()
        partes_divididas = await dividir_arquivo_binario_async(caminho_temp, LIMITE_PARTE_BYTES)
        split_dur = time.monotonic() - t_split_etapa
        logger.info(f"✂️ [ETAPA 2/3] Split concluído: {len(partes_divididas)} parte(s) em {split_dur:.2f}s")

        titulo = tmdb_info.get('title') or tmdb_info.get('name') or nome_base
        data_rel = tmdb_info.get('release_date') or tmdb_info.get('first_air_date') or 'N/A'
        ano = str(data_rel)[:4]
        nota = tmdb_info.get('vote_average', 'N/A')
        sinopse = tmdb_info.get('overview', 'Sem sinopse disponível.')
        sinopse_corta = sinopse[:220] + "..." if len(sinopse) > 220 else sinopse

        t_up_etapa = time.monotonic()
        msg_ids_salvos = []
        for idx_p, arq_parte in enumerate(partes_divididas):
            tag_parte = f" (Bloco {idx_p+1}/{len(partes_divididas)})" if len(partes_divididas) > 1 else ""
            legenda = (
                f"🎬 **{titulo}**{tag_parte}\n"
                f"📅 **Ano:** {ano} | 🌟 **Nota:** {nota}/10\n"
                f"🎧 **Qualidade:** {qualidade}\n\n"
                f"📝 **Sinopse:** {sinopse_corta}"
            )
            if progress_callback:
                progress_callback(f"📤 **A enviar para o Telegram{tag_parte}...**")

            ultimo_up_cb = [0.0]

            def _cb_upload_parte(enviados, total):
                if not progress_callback or total <= 0:
                    return
                agora_cb = time.monotonic()
                if (agora_cb - ultimo_up_cb[0]) >= 5.0 or enviados >= total:
                    ultimo_up_cb[0] = agora_cb
                    pct_up = (enviados / total) * 100
                    mb_env = enviados / (1024 * 1024)
                    mb_tot = total / (1024 * 1024)
                    progress_callback(
                        f"📤 **A enviar para o Telegram{tag_parte}...**\n📊 `{pct_up:.1f}%` ({mb_env:.1f}/{mb_tot:.1f} MB)"
                    )

            handle_arquivo = await upload_paralelo_telegram(
                arq_parte,
                progress_callback=_cb_upload_parte,
                max_workers=3,
            )
            msg = await asyncio.wait_for(
                client.send_file(Config.CANAL_STORAGE_ID, handle_arquivo, caption=legenda, parse_mode='md'),
                timeout=120.0,
            )
            msg_ids_salvos.append(str(msg.id))
        up_dur = time.monotonic() - t_up_etapa
        logger.info(f"✅ [ETAPA 3/3] Upload Telegram completo: {nome_base} ({len(msg_ids_salvos)} parte(s) em {up_dur:.1f}s)")

        url_stream = f"http://{Config.IP_SERVIDOR}:{Config.PORTA_STREAM_LOCAL}/stream/{media_id}"
        with open(caminho_strm, "w", encoding="utf-8") as f:
            f.write(url_stream + "\n")

        salvar_midia(
            media_id=media_id,
            tmdb_id=str(tmdb_info.get('id', '0')),
            tipo=tipo,
            titulo=titulo,
            ano=ano,
            qualidade=qualidade,
            msg_id_telegram=",".join(msg_ids_salvos),
            caminho_strm=caminho_strm,
            status='COMPLETED'
        )
        await atualizar_jellyfin_async()
        return True, nome_base, caminho_strm

    except Exception as e:
        logger.error(f"❌ Falha ao processar mídia {nome_base}: {e}")
        return False, str(e), None
    finally:
        if os.path.exists(caminho_temp):
            try:
                os.remove(caminho_temp)
            except Exception:
                pass
        for p in partes_divididas:
            if os.path.exists(p) and p != caminho_temp:
                try:
                    os.remove(p)
                except Exception:
                    pass
