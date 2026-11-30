import os
import re
import ssl
import time
import math
import asyncio
import requests
import aiohttp
from urllib.parse import urlparse, urlunparse
from telethon import helpers
from telethon.tl.functions.upload import SaveBigFilePartRequest
from telethon.tl.types import InputFileBig

from config import Config
from logger import logger
from database import salvar_midia, carregar_indexadores
from telegram_client import client

LIMITE_PARTE_BYTES = int(1.8 * 1024 * 1024 * 1024)

VIDEO_MAGIC_BYTES = [
    b'\x00\x00\x00\x18ftyp', b'\x00\x00\x00\x20ftyp', b'\x00\x00\x00\x1cftyp',
    b'\x1a\x45\xdf\xa3', b'RIFF'
]

HEADERS_BROWSER = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "*/*",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    "Connection": "keep-alive"
}


def normalizar_url_nextcloud(url: str) -> str:
    """
    Converte links de compartilhamento público do Nextcloud/OwnCloud em URL de download direto.
    Ex: https://163.176.54.117:10443/s/TOKEN -> https://163.176.54.117:10443/s/TOKEN/download
    """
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
    if u.endswith("/manifest.json"):
        u = u[:-len("/manifest.json")]
    return u.rstrip("/")


def extrair_info_stream(s: dict) -> str:
    title = str(s.get("title", ""))
    name = str(s.get("name", ""))
    desc = str(s.get("description", ""))
    texto_full = f"{title} {name} {desc}".lower()

    is_dub = any(termo in texto_full for termo in [
        "dub", "dublado", "dual", "pt-br", "ptbr", "br", "português", "portugues", "nacional", "multi"
    ])

    if "legendado" in texto_full or "subtitled" in texto_full:
        if not ("dub" in texto_full or "dual" in texto_full):
            is_dub = False

    audio = "DUBLADO 🇧🇷" if is_dub else "LEGENDADO 🔤"

    if "4k" in texto_full or "2160p" in texto_full:
        qualidade = "4K 🌟"
    elif "1080p" in texto_full or "fhd" in texto_full:
        qualidade = "1080p FHD 🎬"
    elif "720p" in texto_full or "hd" in texto_full:
        qualidade = "720p HD ⚡"
    else:
        qualidade = "1080p FHD 🎬"

    servidor = ""
    for srv in ["astra", "neon", "carbon", "azure", "fast", "s3", "torrentio", "myembed", "prism", "nower"]:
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

    url_preparada = normalizar_url_nextcloud(url_original)

    if "urltech.gy" in url_preparada:
        match = re.search(r'/(\d+\.mp4)', url_preparada)
        if match:
            id_mp4 = match.group(1)
            url_s3 = f"http://89.222.120.130:34871/s3v3/0-uncategorized/{id_mp4}"
            logger.info(f"⚡ Bypass aplicado: {url_preparada} -> {url_s3}")
            return url_s3

    if "89.222.120.130" in url_preparada:
        return url_preparada

    headers = montar_headers_stream(headers_extra)

    try:
        timeout = aiohttp.ClientTimeout(total=15, connect=8)
        async with aiohttp.ClientSession(headers=headers, timeout=timeout, connector=_criar_connector(url_preparada)) as session:
            async with session.get(url_preparada, allow_redirects=False) as r_redir:
                if r_redir.status in (301, 302, 303, 307, 308) and r_redir.headers.get("Location"):
                    destino = r_redir.headers["Location"]
                    logger.info(f"↪️ Redirect resolvido ({r_redir.status}): {destino}")
                    return destino
    except Exception as e:
        logger.warning(f"⚠️ Resolução de URL padrão mantida: {e}")

    return url_preparada


def ordenar_fontes(resultados: list) -> list:
    def calcular_peso(fonte: dict) -> int:
        score = 0
        idx = str(fonte.get("indexador", "") or "").lower()
        qualidade = str(fonte.get("qualidade", "") or "").lower()
        url = str(fonte.get("url", "") or "").lower()
        texto = f"{idx} {qualidade} {url}"

        if "froststream" in texto or "frost" in idx:
            score += 100

        if "azure" in texto:
            score += 50
        elif "neon" in texto:
            score += 35
        elif "carbon" in texto:
            score += 20
        elif "astra" in texto:
            score += 10

        if "1080p" in qualidade or "fhd" in qualidade:
            score += 5
        elif "720p" in qualidade:
            score += 2

        return score

    return sorted(resultados, key=calcular_peso, reverse=True)


async def consultar_indexador_unico(session: aiohttp.ClientSession, idx: dict, tipo: str, imdb_id: str, season: int = None, episode: int = None) -> list:
    base_url = normalizar_url_base_addon(idx.get("url", ""))
    if not base_url:
        return []

    url = (
        f"{base_url}/stream/movie/{imdb_id}.json"
        if tipo == "movie"
        else f"{base_url}/stream/series/{imdb_id}:{season}:{episode}.json"
    )
    resultados_idx = []
    try:
        timeout = aiohttp.ClientTimeout(total=7.0, connect=4.0)
        async with session.get(url, timeout=timeout) as res:
            if res.status == 200:
                data = await res.json(content_type=None)
                streams = data.get("streams", [])
                for s in streams:
                    url_stream = s.get("url")
                    if isinstance(url_stream, str) and url_stream.startswith("http"):
                        qualidade_info = extrair_info_stream(s)
                        item_fonte = {
                            "indexador": idx["nome"],
                            "qualidade": qualidade_info,
                            "url": url_stream
                        }
                        if isinstance(s.get("headers"), dict) and s.get("headers"):
                            item_fonte["headers"] = s["headers"]
                        resultados_idx.append(item_fonte)
            else:
                logger.warning(f"⚠️ Indexador '{idx['nome']}' retornou HTTP {res.status}")
    except Exception as e:
        logger.warning(f"⚠️ Indexador '{idx['nome']}' ignorado/timeout: {e}")

    return resultados_idx


async def buscar_fontes_indexadores(tipo: str, imdb_id: str, season: int = None, episode: int = None):
    indexadores = list(carregar_indexadores() or [])

    url_frost = "https://froststream.cloutteam.com/usr_a48cee213ab294d6aa0f"
    ja_tem_frost = any(
        "frost" in str(idx.get("nome", "")).lower() or "froststream" in str(idx.get("url", "")).lower()
        for idx in indexadores
    )
    if not ja_tem_frost:
        indexadores.append({
            "nome": "FrostStream",
            "url": url_frost
        })

    if not indexadores:
        return []

    resultados = []
    async with aiohttp.ClientSession(headers=HEADERS_BROWSER) as session:
        tarefas = [
            consultar_indexador_unico(session, idx, tipo, imdb_id, season, episode)
            for idx in indexadores
        ]
        respostas = await asyncio.gather(*tarefas)

        for lista_fonte in respostas:
            resultados.extend(lista_fonte)

    return ordenar_fontes(resultados)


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
            logger.info(f"🧩 Bloco binário {parte_idx} criado ({len(chunk_data) / (1024**2):.1f} MB)")
            parte_idx += 1
            await asyncio.sleep(0)

    return partes_criadas


async def upload_paralelo_telegram(caminho_arquivo: str, progress_callback=None, max_workers: int = 4):
    try:
        tamanho_total = os.path.getsize(caminho_arquivo)
        tamanho_parte = 512 * 1024
        total_partes = math.ceil(tamanho_total / tamanho_parte)
        file_id = helpers.generate_random_long()

        fila_partes = asyncio.Queue()
        for i in range(total_partes):
            await fila_partes.put(i)

        bytes_enviados = 0
        lock = asyncio.Lock()

        async def worker():
            nonlocal bytes_enviados
            with open(caminho_arquivo, 'rb') as f:
                while not fila_partes.empty():
                    try:
                        idx_parte = fila_partes.get_nowait()
                    except asyncio.QueueEmpty:
                        break

                    f.seek(idx_parte * tamanho_parte)
                    chunk = f.read(tamanho_parte)

                    await client(SaveBigFilePartRequest(
                        file_id=file_id,
                        file_part=idx_parte,
                        file_total_parts=total_partes,
                        bytes=chunk
                    ))

                    async with lock:
                        bytes_enviados += len(chunk)
                        if progress_callback:
                            progress_callback(bytes_enviados, tamanho_total)

                    fila_partes.task_done()
                    await asyncio.sleep(0)

        workers = [asyncio.create_task(worker()) for _ in range(max_workers)]
        await asyncio.gather(*workers)

        return InputFileBig(id=file_id, parts=total_partes, name=os.path.basename(caminho_arquivo))
    except Exception as e:
        logger.warning(f"⚠️ Envio paralelo alternado para padrão: {e}")
        return await client.upload_file(caminho_arquivo, progress_callback=progress_callback, part_size_kb=512)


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
    caminho_temp = os.path.join(pasta_dest, f"{nome_base}_temp.mp4")
    partes_divididas = []

    try:
        url_final = await resolver_url_direta_async(url_fonte, headers_extra=headers_extra)
        headers_download = montar_headers_stream(headers_extra)

        logger.info(f"⏳ A iniciar download temporário assíncrono: {nome_base}")
        if progress_callback:
            progress_callback("⏳ **A verificar disponibilidade da mídia...**")

        try:
            timeout_cfg = aiohttp.ClientTimeout(total=None, connect=30, sock_read=30)
            session = aiohttp.ClientSession(
                headers=headers_download,
                timeout=timeout_cfg,
                connector=_criar_connector(url_final)
            )
            try:
                resp_ctx = session.get(url_final, allow_redirects=True)
                r = await resp_ctx.__aenter__()

                if r.status == 403 and "/s/" not in url_final:
                    await resp_ctx.__aexit__(None, None, None)
                    logger.warning(f"⚠️ HTTP 403 no link de origem para {nome_base}. Tentando resolver fonte nova direto na VPS...")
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
                                        logger.info(f"[{nome_base}] ⬇️ Download: {dl_mb:.1f}/{total_mb:.1f} MB ({pct:.1f}%) - {speed:.2f} MB/s")

                                        if progress_callback and (now - last_dl_tg_time >= 5.0):
                                            progress_callback(f"⏳ **A transferir mídia para o servidor...**\n📊 `{pct:.1f}%` ({dl_mb:.1f}/{total_mb:.1f} MB) à `{speed:.1f} MB/s`")
                                            last_dl_tg_time = now
                                    else:
                                        logger.info(f"[{nome_base}] ⬇️ Download: {dl_mb:.1f} MB baixados - {speed:.2f} MB/s")

                                    last_dl_log_time = now
                finally:
                    await resp_ctx.__aexit__(None, None, None)
            finally:
                await session.close()

        except Exception as err:
            raise ValueError(f"Falha na conexão de download assíncrono: {err}")

        if not os.path.exists(caminho_temp) or os.path.getsize(caminho_temp) < 3000000:
            raise ValueError("O ficheiro baixado é demasiado pequeno ou ficou incompleto.")

        partes_divididas = await dividir_arquivo_binario_async(caminho_temp, LIMITE_PARTE_BYTES)

        logger.info(f"🚀 A iniciar upload acelerado ({len(partes_divididas)} bloco(s)) para o Telegram: {nome_base}")
        if progress_callback:
            progress_callback(f"🚀 **A guardar no Telegram Storage ({len(partes_divididas)} bloco(s))...**")

        titulo = tmdb_info.get('title') or tmdb_info.get('name') or nome_base
        data_rel = tmdb_info.get('release_date') or tmdb_info.get('first_air_date') or 'N/A'
        ano = str(data_rel)[:4]
        nota = tmdb_info.get('vote_average', 'N/A')
        sinopse = tmdb_info.get('overview', 'Sem sinopse disponível.')
        sinopse_corta = sinopse[:220] + "..." if len(sinopse) > 220 else sinopse

        msg_ids_salvos = []

        for idx_p, arq_parte in enumerate(partes_divididas):
            tag_parte = f" (Bloco {idx_p+1}/{len(partes_divididas)})" if len(partes_divididas) > 1 else ""
            legenda = (
                f"🎬 **{titulo}**{tag_parte}\n"
                f"📅 **Ano:** {ano} | 🌟 **Nota:** {nota}/10\n"
                f"🎧 **Qualidade:** {qualidade}\n\n"
                f"📝 **Sinopse:** {sinopse_corta}\n\n"
                f"📌 _Ficheiro hospedado permanentemente para o Jellyfin._"
            )

            last_up_log_time = [time.time()]
            last_up_tg_time = [time.time()]
            up_start_time = time.time()

            def upload_progress(current, total):
                now = time.time()
                if now - last_up_log_time[0] >= 2.0 or current == total:
                    elapsed = now - up_start_time
                    speed = (current / (1024 * 1024)) / elapsed if elapsed > 0 else 0
                    up_mb = current / (1024 * 1024)
                    total_mb = total / (1024 * 1024)
                    pct = (current / total) * 100 if total > 0 else 0

                    logger.info(f"[{nome_base}{tag_parte}] ⚡ Upload Paralelo: {up_mb:.1f}/{total_mb:.1f} MB ({pct:.1f}%) - {speed:.2f} MB/s")
                    last_up_log_time[0] = now

                    if progress_callback and (now - last_up_tg_time[0] >= 5.0 or current == total):
                        progress_callback(f"🚀 **A guardar no Telegram Storage{tag_parte}...**\n📊 `{pct:.1f}%` ({up_mb:.1f}/{total_mb:.1f} MB) à `{speed:.1f} MB/s`")
                        last_up_tg_time[0] = now

            handle_arquivo = await upload_paralelo_telegram(
                arq_parte,
                progress_callback=upload_progress,
                max_workers=4
            )
            msg = await client.send_file(
                Config.CANAL_STORAGE_ID,
                handle_arquivo,
                caption=legenda,
                parse_mode='md'
            )
            msg_ids_salvos.append(str(msg.id))

        str_msg_ids = ",".join(msg_ids_salvos)

        url_stream = f"http://{Config.IP_SERVIDOR}:{Config.PORTA_STREAM_LOCAL}/stream/{media_id}"
        caminho_strm = os.path.join(pasta_dest, f"{nome_base}.strm")
        with open(caminho_strm, "w", encoding="utf-8") as f:
            f.write(url_stream + "\n")

        salvar_midia(
            media_id=media_id,
            tmdb_id=str(tmdb_info.get('id', '0')),
            tipo=tipo,
            titulo=titulo,
            ano=ano,
            qualidade=qualidade,
            msg_id_telegram=str_msg_ids,
            caminho_strm=caminho_strm,
            status='COMPLETED'
        )

        await atualizar_jellyfin_async()
        logger.info(f"🎉 Mídia {nome_base} hospedada ({len(msg_ids_salvos)} bloco(s)) e indexada com sucesso!")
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