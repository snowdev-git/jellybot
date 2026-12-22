import os
import re
import json
import time
import logging
import asyncio
import requests
import aiohttp
from aiohttp import web
from config import Config
from logger import logger
from telegram_client import client
from database import (
    init_db,
    obter_midia,
    listar_midias,
    remover_midia,
    adicionar_a_fila,
    obter_proximo_fila,
    reivindicar_proximo_fila,
    recuperar_fila_travada_startup,
    atualizar_status_fila,
    listar_fila,
    remover_item_fila,
    resetar_item_fila,
    obter_mapa_status_midias,
    media_existe_ou_na_fila,
    salvar_config,
    atualizar_url_indexador,
)
from downloader import (
    buscar_fontes_indexadores,
    processar_e_hospedar_midia,
    normalizar_url_nextcloud,
    coletar_e_enfileirar_temporadas_async,
    normalizar_url_base_addon,
    obter_url_froststream_ativa,
)

# ==============================================================================
# 1. ESTADO GLOBAL & FUNÇÕES AUXILIARES
# ==============================================================================
FILA_PAUSADA = False
_WORKER_TASK = None
_WORKER_LOCK = asyncio.Lock()
_ITEM_ATUAL_ID = None
_CACHE_STATUS_SERIES = {}
_TTL_CACHE_SERIES = 1800
_ULTIMA_PREVIA_ADICAO = {
    "titulo": "",
    "resumo": "",
    "quantidade": 0,
    "itens": [],
    "ts": 0
}

COLETOR_JOB = {
    "status": "idle",  # idle | running | done | error
    "atual": "",
    "titulo": "",
    "adicionados": 0,
    "pulados_existentes": 0,
    "pulados_sem_fonte": 0,
    "erros": [],
}


def _registrar_previa(resumo: str, itens_preview: list):
    global _ULTIMA_PREVIA_ADICAO
    _ULTIMA_PREVIA_ADICAO = {
        "titulo": "Prévia da Última Adição / Importação",
        "resumo": resumo,
        "quantidade": len(itens_preview),
        "itens": itens_preview[:8],
        "ts": int(time.time())
    }


def e_fonte_dublada(qualidade_str: str) -> bool:
    q = str(qualidade_str or "").upper()
    tem_pt = any(t in q for t in ["DUBLADO", "PORTUGUÊS", "PORTUGUES", "PT-BR", "PT/BR", "PTBR", "🇧🇷"])
    return tem_pt and "LEGENDADO" not in q


def _extrair_se_catalogacao(texto: str):
    t = str(texto or "")
    m = re.search(r"[Ss](\d{1,2})[ ._-]?[Ee](\d{1,3})", t)
    if m:
        return int(m.group(1)), int(m.group(2))
    m2 = re.search(r"\b(\d{1,2})x(\d{1,3})\b", t)
    if m2:
        return int(m2.group(1)), int(m2.group(2))
    m3 = re.search(r"\b[Ee][Pp]?[ ._-]?(\d{1,3})\b", t)
    if m3:
        return 1, int(m3.group(1))
    return None, None


def _resolver_metadados_serie_catalogacao(tmdb_id_raw: str, titulo_raw: str, ano_raw: str) -> dict:
    tid = str(tmdb_id_raw or "").strip()
    tit = re.sub(r'[\\/*?:"<>|]', "", str(titulo_raw or "")).strip()
    ano = str(ano_raw or "").strip()[:4]
    meta = {
        "id": tid if tid.isdigit() else "0",
        "name": tit or "Serie",
        "first_air_date": f"{ano}-01-01" if ano.isdigit() and ano != "0000" else "0000",
        "vote_average": "N/A",
        "overview": "Catalogado automaticamente pela aplicação."
    }

    if not Config.TMDB_API_KEY:
        return meta

    try:
        if meta["id"] != "0":
            r = requests.get(
                f"https://api.themoviedb.org/3/tv/{meta['id']}?api_key={Config.TMDB_API_KEY}&language=pt-BR",
                timeout=8
            )
            if r.status_code == 200:
                d = r.json()
                meta.update({
                    "id": str(d.get("id") or meta["id"]),
                    "name": re.sub(r'[\\/*?:"<>|]', "", str(d.get("name") or meta["name"])).strip(),
                    "first_air_date": str(d.get("first_air_date") or meta["first_air_date"]),
                    "vote_average": d.get("vote_average", "N/A"),
                    "overview": str(d.get("overview") or meta["overview"])
                })
                return meta

        if tit:
            r = requests.get(
                f"https://api.themoviedb.org/3/search/tv?api_key={Config.TMDB_API_KEY}&query={tit}&language=pt-BR",
                timeout=8
            )
            if r.status_code == 200:
                res = (r.json().get("results") or [])
                if res:
                    top = res[0]
                    meta.update({
                        "id": str(top.get("id") or meta["id"]),
                        "name": re.sub(r'[\\/*?:"<>|]', "", str(top.get("name") or meta["name"])).strip(),
                        "first_air_date": str(top.get("first_air_date") or meta["first_air_date"]),
                        "vote_average": top.get("vote_average", "N/A"),
                        "overview": str(top.get("overview") or meta["overview"])
                    })
    except Exception as e:
        logger.warning(f"⚠️ Catalogação TMDB usou fallback para '{tit}': {e}")

    return meta


async def notificar_telegram_admin(texto: str, caminho_file: str = None):
    if Config.ADMIN_ID and Config.ADMIN_ID != 0:
        try:
            if caminho_file and os.path.exists(caminho_file):
                await client.send_file(Config.ADMIN_ID, caminho_file, caption=texto, parse_mode='md')
            else:
                await client.send_message(Config.ADMIN_ID, texto, parse_mode='md')
        except Exception as e:
            logger.warning(f"⚠️ Não foi possível enviar notificação ao Admin ({Config.ADMIN_ID}): {e}")


def _episodio_ja_lancado(ep: dict, hoje_str: str) -> bool:
    air_date = str(ep.get("air_date") or "").strip()
    if not air_date:
        return True
    return air_date <= hoje_str


async def avaliar_estado_serie_tmdb(session: aiohttp.ClientSession, tmdb_id: str, salvos_series: list, fila_itens: list) -> dict:
    agora = time.time()
    cache_key = str(tmdb_id)
    cached = _CACHE_STATUS_SERIES.get(cache_key)

    baixados_set = set()
    em_fila_set = set()

    for m in salvos_series:
        if str(m.get("tipo")) == "series" and str(m.get("status")) == "COMPLETED":
            match = re.match(r"^tv_(\d+)_s(\d+)e(\d+)$", str(m.get("media_id", "")))
            if match and match.group(1) == cache_key:
                baixados_set.add((int(match.group(2)), int(match.group(3))))

    for f in fila_itens:
        if str(f.get("tipo")) == "series" and f.get("status") in ("PENDING", "PROCESSING"):
            match = re.match(r"^tv_(\d+)_s(\d+)e(\d+)$", str(f.get("media_id", "")))
            if match and match.group(1) == cache_key:
                em_fila_set.add((int(match.group(2)), int(match.group(3))))

    if cached and (agora - cached["ts"]) < _TTL_CACHE_SERIES:
        dados_tmdb = cached["dados"]
    else:
        dados_tmdb = None
        try:
            url_tv = f"https://api.themoviedb.org/3/tv/{tmdb_id}?api_key={Config.TMDB_API_KEY}&language=pt-BR"
            async with session.get(url_tv, timeout=8) as resp_tv:
                if resp_tv.status == 200:
                    tv_json = await resp_tv.json()
                    seasons = [s for s in (tv_json.get("seasons") or []) if int(s.get("season_number", 0)) > 0]
                    hoje_str = time.strftime("%Y-%m-%d")
                    sem = asyncio.Semaphore(6)

                    async def _fetch_season(s_num: int):
                        url_s = f"https://api.themoviedb.org/3/tv/{tmdb_id}/season/{s_num}?api_key={Config.TMDB_API_KEY}&language=pt-BR"
                        async with sem:
                            async with session.get(url_s, timeout=8) as resp_s:
                                if resp_s.status == 200:
                                    return await resp_s.json()
                        return None

                    season_nums = [int(s.get("season_number", 1)) for s in seasons]
                    seasons_data = await asyncio.gather(*[_fetch_season(n) for n in season_nums], return_exceptions=True)

                    lancados = []
                    nao_lancados = []

                    for s_num, s_json in zip(season_nums, seasons_data):
                        if not isinstance(s_json, dict):
                            continue
                        for ep in (s_json.get("episodes") or []):
                            ep_num = int(ep.get("episode_number", 1))
                            tupla = (s_num, ep_num)
                            if _episodio_ja_lancado(ep, hoje_str):
                                lancados.append(tupla)
                            else:
                                nao_lancados.append(tupla)

                    dados_tmdb = {
                        "status_serie_tmdb": tv_json.get("status", ""),
                        "lancados": lancados,
                        "nao_lancados": nao_lancados,
                        "total_lancados": len(lancados)
                    }
                    _CACHE_STATUS_SERIES[cache_key] = {"ts": agora, "dados": dados_tmdb}
        except Exception as e:
            logger.warning(f"⚠️ Falha ao consultar temporadas do TMDB para série {tmdb_id}: {e}")

    if not dados_tmdb:
        return {
            "estado_serie": "PARCIAL" if baixados_set else "NAO_BAIXADA",
            "total_baixados": len(baixados_set),
            "total_lancados": 0,
            "novos_disponiveis": 0,
            "proximo_ep": None
        }

    lancados = dados_tmdb["lancados"]
    faltando_lancados = [ep for ep in lancados if ep not in baixados_set]
    faltando_sem_fila = [ep for ep in faltando_lancados if ep not in em_fila_set]

    proximo_ep = None
    if faltando_sem_fila:
        proximo_ep = {"season": faltando_sem_fila[0][0], "episode": faltando_sem_fila[0][1]}
    elif faltando_lancados:
        proximo_ep = {"season": faltando_lancados[0][0], "episode": faltando_lancados[0][1]}

    if len(lancados) > 0 and len(faltando_lancados) == 0:
        estado_serie = "COMPLETA"
    elif len(baixados_set) > 0 and len(faltando_sem_fila) > 0:
        estado_serie = "NOVO_EPISODIO"
    elif len(baixados_set) > 0:
        estado_serie = "PARCIAL"
    else:
        estado_serie = "NAO_BAIXADA"

    return {
        "estado_serie": estado_serie,
        "total_baixados": len(baixados_set),
        "total_lancados": len(lancados),
        "novos_disponiveis": len(faltando_sem_fila),
        "proximo_ep": proximo_ep
    }


# ==============================================================================
# 2. WORKER DA FILA DE PROCESSAMENTO
# ==============================================================================
async def worker_fila_processamento():
    global FILA_PAUSADA, _ITEM_ATUAL_ID
    logger.info("⚙️ Worker de Fila de Espera iniciado (concorrência estrita: 1 item por vez)...")
    while True:
        try:
            if not FILA_PAUSADA and not _WORKER_LOCK.locked():
                async with _WORKER_LOCK:
                    if FILA_PAUSADA:
                        await asyncio.sleep(2)
                        continue
                    item = reivindicar_proximo_fila()
                    if item:
                        item_id = item['id']
                        titulo = item['titulo']
                        qualidade = item['qualidade']
                        url_fonte = item['url_fonte']
                        tipo = item['tipo']
                        tmdb_info = item['tmdb_info']
                        headers_extra = tmdb_info.get("headers_extra") if isinstance(tmdb_info, dict) else None

                        _ITEM_ATUAL_ID = item_id
                        try:
                            logger.info(f"▶️ [FILA] A iniciar processamento do item #{item_id}: {titulo}")

                            if url_fonte == "AUTO_SEARCH_DUBLADO" or not url_fonte:
                                atualizar_status_fila(item_id, 'PROCESSING', '🔍 Buscando fonte DUBLADA atualizada...')

                                tmdb_id = tmdb_info.get('id')
                                season_num = tmdb_info.get('season_number', 1)
                                ep_num = tmdb_info.get('episode_number', 1)

                                url_tmdb = f"https://api.themoviedb.org/3/tv/{tmdb_id}?api_key={Config.TMDB_API_KEY}&language=pt-BR&append_to_response=external_ids"
                                imdb_id = None
                                try:
                                    async with aiohttp.ClientSession() as session:
                                        async with session.get(url_tmdb, timeout=aiohttp.ClientTimeout(total=10)) as resp_tv:
                                            if resp_tv.status == 200:
                                                res_tv = await resp_tv.json()
                                                imdb_id = res_tv.get('external_ids', {}).get('imdb_id')
                                except Exception:
                                    imdb_id = None

                                if not imdb_id:
                                    atualizar_status_fila(item_id, 'FAILED', '❌ IMDB ID não encontrado', erro_msg='Sem IMDB ID')
                                    await notificar_telegram_admin(f"❌ **Falha ao buscar fonte:** `{titulo}` (IMDB ID não encontrado)")
                                    await asyncio.sleep(2)
                                    continue

                                opcoes = await buscar_fontes_indexadores("series", imdb_id, int(season_num), int(ep_num))
                                dublados = [opt for opt in opcoes if e_fonte_dublada(opt.get('qualidade', ''))]

                                if not dublados:
                                    atualizar_status_fila(item_id, 'FAILED', '❌ Nenhuma fonte DUBLADA encontrada', erro_msg='Sem links dublados')
                                    await notificar_telegram_admin(f"⚠️ **Item pulado (Sem fonte DUBLADA):** `{titulo}`\nNenhuma opção dublada encontrada no momento do download.")
                                    await asyncio.sleep(2)
                                    continue

                                fonte_escolhida = dublados[0]
                                url_fonte = fonte_escolhida['url']
                                qualidade = fonte_escolhida['qualidade']
                                headers_extra = fonte_escolhida.get('headers') or headers_extra

                            if FILA_PAUSADA:
                                resetar_item_fila(item_id)
                                logger.info(f"⏸️ [FILA] Fila pausada antes do download; item #{item_id} devolvido para PENDING.")
                                await asyncio.sleep(2)
                                continue

                            msg_inicio = f"⏳ **[JellyBot Web] Processamento Iniciado:**\n🎬 `{titulo}`\n🎧 Qualidade: `{qualidade}`"
                            await notificar_telegram_admin(msg_inicio)

                            atualizar_status_fila(item_id, 'PROCESSING', '⏳ A verificar fonte de vídeo...')

                            def callback_progresso(msg_status):
                                atualizar_status_fila(item_id, 'PROCESSING', str(msg_status))

                            sucesso, msg_res, caminho_strm = await processar_e_hospedar_midia(
                                url_fonte=url_fonte,
                                tipo=tipo,
                                tmdb_info=tmdb_info,
                                qualidade=qualidade,
                                progress_callback=callback_progresso,
                                headers_extra=headers_extra,
                            )

                            if sucesso:
                                if tipo == "series" and tmdb_info.get("id"):
                                    _CACHE_STATUS_SERIES.pop(str(tmdb_info.get("id")), None)
                                atualizar_status_fila(item_id, 'COMPLETED', '✅ Processado com sucesso e ativo no Jellyfin!')
                                logger.info(f"🎉 [FILA] Item #{item_id} ({titulo}) concluído com sucesso!")
                                msg_sucesso = (
                                    f"🎉 **[JellyBot Web] Mídia Concluída com Sucesso!**\n\n"
                                    f"🎬 **Mídia:** `{titulo}`\n"
                                    f"🎧 **Qualidade:** `{qualidade}`\n"
                                    f"📂 **Caminho .strm:** `{caminho_strm}`\n\n"
                                    f"👉 _Disponível no Jellyfin!_"
                                )
                                await notificar_telegram_admin(msg_sucesso, caminho_file=caminho_strm)
                            else:
                                atualizar_status_fila(item_id, 'FAILED', '❌ Falha ao processar', erro_msg=str(msg_res))
                                logger.error(f"❌ [FILA] Falha no item #{item_id} ({titulo}): {msg_res}")
                                msg_erro = f"❌ **[JellyBot Web] Falha ao Processar:**\n🎬 `{titulo}`\n⚠️ Erro: `{msg_res}`"
                                await notificar_telegram_admin(msg_erro)
                        except Exception as item_err:
                            atualizar_status_fila(item_id, 'FAILED', '❌ Erro inesperado no worker', erro_msg=str(item_err))
                            logger.error(f"❌ [FILA] Exceção não tratada no item #{item_id} ({titulo}): {item_err}")
                        finally:
                            _ITEM_ATUAL_ID = None

            await asyncio.sleep(3)
        except Exception as e:
            logger.error(f"⚠️ Erro no worker da fila: {e}")
            await asyncio.sleep(5)


# ==============================================================================
# 3. STREAMING TELEGRAM (/stream/{media_id})
# ==============================================================================
async def handle_stream(request):
    media_id = request.match_info.get("media_id")
    midia = obter_midia(media_id)

    if not midia:
        if media_id and media_id.isdigit():
            msg_ids_raw = media_id
        else:
            return web.Response(status=404, text="Mídia não encontrada na base de dados.")
    else:
        msg_ids_raw = str(midia["msg_id_telegram"])

    msg_ids = [int(m.strip()) for m in msg_ids_raw.split(",") if m.strip().isdigit()]

    if not msg_ids:
        return web.Response(status=404, text="Nenhum ID de mensagem registrado no Telegram Storage.")

    try:
        mensagens = await client.get_messages(Config.CANAL_STORAGE_ID, ids=msg_ids)
        if not isinstance(mensagens, list):
            mensagens = [mensagens]

        mensagens = [m for m in mensagens if m and m.media]
        if not mensagens:
            return web.Response(status=404, text="Arquivos de mídia não encontrados no canal do Telegram.")

        tamanho_total = sum(m.file.size for m in mensagens)

        range_header = request.headers.get("Range")
        start = 0
        end = tamanho_total - 1
        status_code = 200

        if range_header:
            status_code = 206
            if range_header.startswith("bytes="):
                range_val = range_header.replace("bytes=", "").strip()
                if range_val.startswith("-"):
                    suffix_length = int(range_val[1:])
                    start = max(0, tamanho_total - suffix_length)
                    end = tamanho_total - 1
                elif "-" in range_val:
                    parts = range_val.split("-")
                    if parts[0].isdigit():
                        start = int(parts[0])
                    if parts[1].isdigit():
                        end = int(parts[1])

        end = min(end, tamanho_total - 1)
        start = max(0, min(start, end))
        length = end - start + 1

        headers = {
            "Content-Type": "application/octet-stream",
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{end}/{tamanho_total}",
            "Content-Length": str(length),
            "Access-Control-Allow-Origin": "*"
        }

        if request.method == "HEAD":
            return web.Response(status=status_code, headers=headers)

        response = web.StreamResponse(status=status_code, headers=headers)
        await response.prepare(request)

        offset_atual = 0
        for msg in mensagens:
            tamanho_parte = msg.file.size
            inicio_parte = offset_atual
            fim_parte = offset_atual + tamanho_parte - 1

            if start <= fim_parte and end >= inicio_parte:
                req_start = max(0, start - inicio_parte)
                req_end = min(tamanho_parte - 1, end - inicio_parte)

                async for chunk in client.iter_download(msg.media, offset=req_start, request_size=512 * 1024):
                    if request.transport.is_closing():
                        break

                    bytes_a_enviar = chunk[:min(len(chunk), req_end - req_start + 1)]
                    await response.write(bytes_a_enviar)
                    req_start += len(bytes_a_enviar)
                    if req_start > req_end:
                        break

            offset_atual += tamanho_parte
            if offset_atual > end:
                break

        await response.write_eof()
        return response

    except Exception as e:
        logger.error(f"❌ Erro ao servir stream {media_id}: {e}")
        return web.Response(status=500, text=f"Erro interno no servidor de streaming: {e}")


# ==============================================================================
# 4. FROSTSTREAM ADDON & COLETOR DE TEMPORADAS
# ==============================================================================
async def api_get_froststream(request):
    url_ativa = obter_url_froststream_ativa()
    return web.json_response({
        "success": True,
        "url": url_ativa,
        "manifest_url": f"{url_ativa}/manifest.json" if url_ativa else "",
        "configure_url": Config.FROSTSTREAM_CONFIGURE_URL,
    })


async def api_set_froststream(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "message": "JSON inválido."}, status=400)

    base_url = normalizar_url_base_addon(data.get("url", ""))
    if not base_url.startswith(("http://", "https://")):
        return web.json_response({"success": False, "message": "URL do FrostStream inválida."}, status=400)

    manifest_ok = False
    manifest_status = None
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{base_url}/manifest.json", timeout=aiohttp.ClientTimeout(total=8)) as r:
                manifest_status = r.status
                manifest_ok = r.status == 200
    except Exception as e:
        logger.warning(f"⚠️ Falha ao testar manifest do FrostStream: {e}")
        manifest_ok = False

    salvar_config("froststream_url", base_url)
    atualizar_url_indexador("FrostStream", base_url, ativo=1)

    return web.json_response({
        "success": True,
        "url": base_url,
        "manifest_url": f"{base_url}/manifest.json",
        "manifest_ok": manifest_ok,
        "manifest_status": manifest_status,
        "message": "FrostStream atualizado!" if manifest_ok else "Salvo no banco (manifest não respondeu no teste)."
    })


async def _rodar_coletor_temporadas_bg(payload: dict):
    global COLETOR_JOB
    COLETOR_JOB = {
        "status": "running",
        "atual": "Consultando TMDB...",
        "titulo": "",
        "adicionados": 0,
        "pulados_existentes": 0,
        "pulados_sem_fonte": 0,
        "erros": [],
    }

    def _cb(texto):
        COLETOR_JOB["atual"] = texto

    try:
        res = await coletar_e_enfileirar_temporadas_async(
            tmdb_id=str(payload.get("tmdb_id", "")).strip(),
            temporadas_raw=payload.get("temporadas", "1"),
            ep_inicio=int(payload.get("ep_inicio") or 1),
            apenas_dublado=bool(payload.get("apenas_dublado", True)),
            addon_url_override=str(payload.get("addon_url") or "").strip(),
            progress_cb=_cb,
        )
        COLETOR_JOB.update({
            "status": "done",
            "atual": "Concluído",
            "titulo": res["titulo"],
            "adicionados": res["adicionados"],
            "pulados_existentes": res["pulados_existentes"],
            "pulados_sem_fonte": res["pulados_sem_fonte"],
            "erros": res["erros"],
        })
        if res["adicionados"] > 0:
            _CACHE_STATUS_SERIES.pop(str(res["tmdb_id"]), None)
            _registrar_previa(
                f"Coletor FrostStream — {res['titulo']}: {res['adicionados']} ep(s) na fila",
                [{"titulo": f"{res['titulo']} (T{res['temporadas']})", "qualidade": "FrostStream", "status": "PENDING"}]
            )
            await notificar_telegram_admin(
                f"⚡ **[Coletor FrostStream] {res['titulo']}**\n"
                f"📥 **Na fila:** `{res['adicionados']}` | ⏭️ **Existentes:** `{res['pulados_existentes']}` | ⚠️ **Sem fonte:** `{res['pulados_sem_fonte']}`"
            )
    except Exception as e:
        logger.error(f"❌ Erro no coletor de temporadas: {e}")
        COLETOR_JOB["status"] = "error"
        COLETOR_JOB["atual"] = str(e)
        COLETOR_JOB["erros"].append(str(e))


async def api_collector_seasons(request):
    if COLETOR_JOB.get("status") == "running":
        return web.json_response(
            {"success": False, "message": "Já existe uma coleta de temporadas em andamento."},
            status=409,
        )

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"success": False, "message": "JSON inválido."}, status=400)

    tmdb_id = str(data.get("tmdb_id") or "").strip()
    if not tmdb_id:
        return web.json_response({"success": False, "message": "Informe o TMDB ID da série."}, status=400)

    try:
        ep_inicio = int(data.get("ep_inicio") or 1)
        if ep_inicio < 1:
            ep_inicio = 1
    except (TypeError, ValueError):
        return web.json_response({"success": False, "message": "Episódio inicial inválido."}, status=400)

    data["ep_inicio"] = ep_inicio
    COLETOR_JOB["status"] = "running"
    COLETOR_JOB["atual"] = "Iniciando coleta..."
    asyncio.create_task(_rodar_coletor_temporadas_bg(data))
    return web.json_response({"success": True, "message": "Coleta de temporadas iniciada na VPS!"})


async def api_collector_seasons_status(request):
    return web.json_response(dict(COLETOR_JOB))


# ==============================================================================
# 5. API TMDB, FONTES & CATÁLOGO
# ==============================================================================
async def api_search(request):
    q = request.query.get('q', '').strip()
    tipo = request.query.get('tipo', 'movie')
    if not q:
        return web.json_response([])
    url = f"https://api.themoviedb.org/3/search/{tipo}?api_key={Config.TMDB_API_KEY}&query={q}&language=pt-BR"
    try:
        res = requests.get(url, timeout=10).json().get("results", [])[:12]
        mapa_status = obter_mapa_status_midias()
        salvos_series = listar_midias("series") if tipo == 'tv' else []
        fila_itens = listar_fila() if tipo == 'tv' else []

        async with aiohttp.ClientSession() as session:
            for item in res:
                if tipo == 'movie':
                    nome_limpo = re.sub(r'[\\/*?:"<>|]', "", str(item.get("title", "Filme"))).strip()
                    ano = str(item.get("release_date", "0000"))[:4]
                    nome_slug = re.sub(r'\W+', '_', nome_limpo).lower()
                    media_id = f"movie_{item.get('id')}_{nome_slug}_{ano}"
                    item['status_local'] = mapa_status.get(media_id)
                else:
                    media_id = f"tv_show_{item.get('id')}"
                    item['status_local'] = mapa_status.get(media_id)
                    estado_info = await avaliar_estado_serie_tmdb(session, str(item.get('id')), salvos_series, fila_itens)
                    item.update(estado_info)

        return web.json_response(res)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


async def api_details(request):
    tmdb_id = request.query.get('tmdb_id')
    tipo = request.query.get('tipo', 'movie')

    url = f"https://api.themoviedb.org/3/{tipo}/{tmdb_id}?api_key={Config.TMDB_API_KEY}&language=pt-BR&append_to_response=external_ids"
    try:
        res = requests.get(url, timeout=10).json()
        mapa_status = obter_mapa_status_midias()

        if tipo == 'movie':
            nome_limpo = re.sub(r'[\\/*?:"<>|]', "", str(res.get("title", "Filme"))).strip()
            ano = str(res.get("release_date", "0000"))[:4]
            nome_slug = re.sub(r'\W+', '_', nome_limpo).lower()
            media_id = f"movie_{res.get('id')}_{nome_slug}_{ano}"
            res['status_local'] = mapa_status.get(media_id)
        else:
            salvos_series = listar_midias("series")
            fila_itens = listar_fila()
            async with aiohttp.ClientSession() as session:
                estado_info = await avaliar_estado_serie_tmdb(session, str(tmdb_id), salvos_series, fila_itens)
                res.update(estado_info)

        return web.json_response(res)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


async def api_episodes(request):
    tmdb_id = request.query.get('tmdb_id')
    season = request.query.get('season', '1')

    url = f"https://api.themoviedb.org/3/tv/{tmdb_id}/season/{season}?api_key={Config.TMDB_API_KEY}&language=pt-BR"
    try:
        res = requests.get(url, timeout=10).json()
        episodes = res.get('episodes', [])
        mapa_status = obter_mapa_status_midias()
        hoje_str = time.strftime("%Y-%m-%d")

        for ep in episodes:
            ep_num = ep.get('episode_number', 1)
            media_id = f"tv_{tmdb_id}_s{int(season):02d}e{int(ep_num):02d}"
            ep['status_local'] = mapa_status.get(media_id)
            ep['lancado'] = _episodio_ja_lancado(ep, hoje_str)

        return web.json_response(episodes)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


async def api_sources(request):
    tmdb_id = request.query.get('tmdb_id')
    tipo = request.query.get('tipo', 'movie')
    season = request.query.get('season')
    episode = request.query.get('episode')

    if tipo == 'movie':
        url_tmdb = f"https://api.themoviedb.org/3/movie/{tmdb_id}?api_key={Config.TMDB_API_KEY}&language=pt-BR&append_to_response=external_ids"
    else:
        url_tmdb = f"https://api.themoviedb.org/3/tv/{tmdb_id}?api_key={Config.TMDB_API_KEY}&language=pt-BR&append_to_response=external_ids"

    try:
        res_tmdb = requests.get(url_tmdb, timeout=10).json()
        imdb_id = res_tmdb.get('external_ids', {}).get('imdb_id')
        if not imdb_id:
            return web.json_response({"error": "IMDB ID não encontrado no TMDB."}, status=404)

        if tipo == 'movie':
            opcoes = await buscar_fontes_indexadores("movie", imdb_id)
        else:
            opcoes = await buscar_fontes_indexadores("series", imdb_id, int(season), int(episode))

        dublados = [opt for opt in opcoes if e_fonte_dublada(opt.get('qualidade', ''))]
        outros = [opt for opt in opcoes if opt not in dublados]

        return web.json_response({"tmdb_info": res_tmdb, "opcoes": dublados + outros})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


# ==============================================================================
# 6. API FILA, NEXTCLOUD, IMPORTAÇÃO JSON & LOTE DE TEMPORADA
# ==============================================================================
async def api_add_queue(request):
    data = await request.json()
    tipo = data.get("tipo")
    tmdb_info = data.get("tmdb_info")
    qualidade = data.get("qualidade")
    url_fonte = data.get("url_fonte")

    if tipo == "movie":
        nome_limpo = re.sub(r'[\\/*?:"<>|]', "", str(tmdb_info.get("title", "Filme"))).strip()
        ano = str(tmdb_info.get("release_date", "0000"))[:4]
        nome_slug = re.sub(r'\W+', '_', nome_limpo).lower()
        media_id = f"movie_{tmdb_info.get('id')}_{nome_slug}_{ano}"
        titulo = f"{nome_limpo} ({ano})"
    else:
        nome_limpo = re.sub(r'[\\/*?:"<>|]', "", str(tmdb_info.get("name", "Serie"))).strip()
        season_num = int(data.get("season", 1))
        ep_num = int(data.get("episode", 1))
        tmdb_info['season_number'] = season_num
        tmdb_info['episode_number'] = ep_num
        media_id = f"tv_{tmdb_info.get('id')}_s{season_num:02d}e{ep_num:02d}"
        titulo = f"{nome_limpo} S{season_num:02d}E{ep_num:02d}"
        ano = str(tmdb_info.get("first_air_date", "0000"))[:4]

    adicionar_a_fila(media_id, tipo, tmdb_info.get('id'), titulo, ano, qualidade, url_fonte, tmdb_info)
    if tipo == "series" and tmdb_info.get("id"):
        _CACHE_STATUS_SERIES.pop(str(tmdb_info.get("id")), None)

    _registrar_previa(
        f"Adicionado manualmente: {titulo}",
        [{"titulo": titulo, "qualidade": qualidade, "status": "PENDING"}]
    )

    msg_add = f"📥 **[Web UI] Novo Item Adicionado à Fila:**\n🎬 `{titulo}`\n🎧 Qualidade: `{qualidade}`"
    await notificar_telegram_admin(msg_add)

    return web.json_response({"success": True, "message": f"{titulo} adicionado à fila!"})


async def api_nextcloud_add(request):
    try:
        data = await request.json()
        url_raw = str(data.get("url_nextcloud", "")).strip()
        if not url_raw.startswith(("http://", "https://")):
            return web.json_response({"success": False, "message": "Informe uma URL válida do Nextcloud (http/https)."}, status=400)

        url_download = normalizar_url_nextcloud(url_raw)
        tipo_raw = str(data.get("tipo", "tv")).strip().lower()
        tipo = "movie" if tipo_raw in ("movie", "filme") else "series"
        tmdb_id = str(data.get("tmdb_id") or "0").strip()
        titulo_input = re.sub(r'[\\/*?:"<>|]', "", str(data.get("titulo") or "")).strip()
        ano_input = str(data.get("ano") or "0000").strip()[:4] or "0000"
        qualidade = str(data.get("qualidade") or "1080p FHD (DUBLADO 🇧🇷) [Nextcloud]").strip()

        tmdb_meta = {}
        if tmdb_id and tmdb_id != "0" and Config.TMDB_API_KEY:
            rota_tmdb = "movie" if tipo == "movie" else "tv"
            try:
                resp_tmdb = requests.get(
                    f"https://api.themoviedb.org/3/{rota_tmdb}/{tmdb_id}?api_key={Config.TMDB_API_KEY}&language=pt-BR",
                    timeout=8
                )
                if resp_tmdb.status_code == 200:
                    tmdb_meta = resp_tmdb.json()
            except Exception:
                tmdb_meta = {}

        if tipo == "movie":
            nome_base = titulo_input or re.sub(r'[\\/*?:"<>|]', "", str(tmdb_meta.get("title") or "Filme")).strip() or "Filme"
            ano = ano_input if ano_input != "0000" else (str(tmdb_meta.get("release_date") or "0000")[:4] or "0000")
            nome_slug = re.sub(r'\W+', '_', nome_base).lower()
            media_id = f"movie_{tmdb_id}_{nome_slug}_{ano}"
            titulo = f"{nome_base} ({ano})" if ano and ano != "0000" else nome_base
            tmdb_info = {
                **tmdb_meta,
                "id": tmdb_id,
                "title": nome_base,
                "release_date": tmdb_meta.get("release_date") or f"{ano}-01-01"
            }
        else:
            season_num = int(data.get("season", 1))
            ep_num = int(data.get("episode", 1))
            nome_base = titulo_input or re.sub(r'[\\/*?:"<>|]', "", str(tmdb_meta.get("name") or "Serie")).strip() or "Serie"
            ano = ano_input if ano_input != "0000" else (str(tmdb_meta.get("first_air_date") or "0000")[:4] or "0000")
            media_id = f"tv_{tmdb_id}_s{season_num:02d}e{ep_num:02d}"
            titulo = f"{nome_base} S{season_num:02d}E{ep_num:02d}"
            tmdb_info = {
                **tmdb_meta,
                "id": tmdb_id,
                "name": nome_base,
                "season_number": season_num,
                "episode_number": ep_num,
                "first_air_date": tmdb_meta.get("first_air_date") or f"{ano}-01-01"
            }

        adicionar_a_fila(media_id, tipo, tmdb_id, titulo, ano, qualidade, url_download, tmdb_info)
        if tipo == "series" and tmdb_id and tmdb_id != "0":
            _CACHE_STATUS_SERIES.pop(str(tmdb_id), None)

        _registrar_previa(
            f"Nextcloud na fila: {titulo}",
            [{"titulo": titulo, "qualidade": qualidade, "status": "PENDING"}]
        )

        msg_add = f"☁️ **[Nextcloud] Novo Item Enviado à Fila:**\n🎬 `{titulo}`\n🎧 Qualidade: `{qualidade}`"
        await notificar_telegram_admin(msg_add)

        return web.json_response({
            "success": True,
            "url_download": url_download,
            "message": f"{titulo} adicionado à fila via Nextcloud!"
        })
    except Exception as e:
        logger.error(f"❌ Erro ao adicionar item via Nextcloud: {e}")
        return web.json_response({"success": False, "message": str(e)}, status=500)


async def api_season_import_batch(request):
    try:
        data = await request.json()
        tmdb_id_in = str(data.get("tmdb_id") or "").strip()
        titulo_in = str(data.get("titulo") or "").strip()
        ano_in = str(data.get("ano") or "").strip()
        temporada_filtro = int(data["season"]) if str(data.get("season") or "").strip().isdigit() else None
        qualidade = str(data.get("qualidade") or "1080p FHD (DUBLADO 🇧🇷) [Nextcloud]").strip()
        linhas_raw = str(data.get("linhas") or "").splitlines()

        if not linhas_raw:
            return web.json_response({"success": False, "message": "Informe ao menos uma linha com episódio e URL."}, status=400)

        serie_meta = _resolver_metadados_serie_catalogacao(tmdb_id_in, titulo_in, ano_in)
        tmdb_id = str(serie_meta["id"])
        nome_limpo = re.sub(r'[\\/*?:"<>|]', "", str(serie_meta["name"])).strip() or "Serie"
        ano = str(serie_meta.get("first_air_date") or "0000")[:4] or "0000"

        candidatos = []
        linhas_sem_padrao = 0

        for linha in linhas_raw:
            l = linha.strip()
            if not l or l.startswith("#"):
                continue

            url_match = re.search(r"https?://\S+", l)
            if not url_match:
                linhas_sem_padrao += 1
                continue
            url_limpa = normalizar_url_nextcloud(url_match.group(0).rstrip(",;\"'"))

            s_num, e_num = _extrair_se_catalogacao(l)
            if not s_num or not e_num:
                linhas_sem_padrao += 1
                continue

            if temporada_filtro is not None and s_num != temporada_filtro:
                continue

            candidatos.append({
                "season": s_num,
                "episode": e_num,
                "url": url_limpa
            })

        candidatos.sort(key=lambda x: (x["season"], x["episode"]))

        adicionados = 0
        duplicados = 0
        preview_itens = []

        for ep in candidatos:
            s_num = ep["season"]
            e_num = ep["episode"]
            media_id = f"tv_{tmdb_id}_s{s_num:02d}e{e_num:02d}"

            if media_existe_ou_na_fila(media_id):
                duplicados += 1
                continue

            titulo_ep = f"{nome_limpo} S{s_num:02d}E{e_num:02d}"
            tmdb_info_ep = {
                **serie_meta,
                "season_number": s_num,
                "episode_number": e_num
            }

            adicionar_a_fila(
                media_id=media_id,
                tipo="series",
                tmdb_id=tmdb_id,
                titulo=titulo_ep,
                ano=ano,
                qualidade=qualidade,
                url_fonte=ep["url"],
                tmdb_info=tmdb_info_ep
            )
            adicionados += 1
            preview_itens.append({"titulo": titulo_ep, "qualidade": qualidade, "status": "PENDING"})

        if tmdb_id and tmdb_id != "0":
            _CACHE_STATUS_SERIES.pop(tmdb_id, None)

        if adicionados > 0:
            _registrar_previa(
                f"{nome_limpo}: {adicionados} episódio(s) catalogado(s) e ordenados ({duplicados} duplicado(s))",
                preview_itens
            )
            await notificar_telegram_admin(
                f"🎬 **[Catalogador de Temporada] {nome_limpo}**\n"
                f"✅ **Adicionados em ordem:** `{adicionados}`\n"
                f"⏭️ **Duplicados ignorados:** `{duplicados}`"
            )

        return web.json_response({
            "success": True,
            "adicionados": adicionados,
            "duplicados": duplicados,
            "linhas_ignoradas": linhas_sem_padrao,
            "tmdb_id": tmdb_id,
            "titulo": nome_limpo,
            "message": f"{nome_limpo}: {adicionados} episódio(s) na fila em ordem ({duplicados} duplicado(s) ignorado(s))."
        })
    except Exception as e:
        logger.error(f"❌ Erro na importação catalogada de temporada: {e}")
        return web.json_response({"success": False, "message": str(e)}, status=500)


async def api_import_links(request):
    try:
        reader = await request.multipart()
        field = await reader.next()
        if not field or field.name != 'file':
            return web.json_response({"success": False, "message": "Envie um arquivo JSON no campo 'file'."}, status=400)

        conteudo = await field.read(decode=True)
        dados = json.loads(conteudo.decode('utf-8'))
        itens = dados.get("itens", []) if isinstance(dados, dict) else dados

        if not isinstance(itens, list) or not itens:
            return web.json_response({"success": False, "message": "Arquivo JSON vazio ou formato inválido."}, status=400)

        adicionados = 0
        ignorados_duplicados = 0
        ignorados_invalidos = 0
        series_afetadas = set()
        preview_itens = []

        for item in itens:
            if not isinstance(item, dict):
                ignorados_invalidos += 1
                continue

            url = str(item.get("url", "")).strip()
            tipo_raw = str(item.get("tipo", "tv")).strip().lower()
            tipo = "movie" if tipo_raw in ("movie", "filme") else "series"
            tmdb_id = str(item.get("tmdb_id") or item.get("id") or "0").strip()
            titulo_base = re.sub(r'[\\/*?:"<>|]', "", str(item.get("titulo") or item.get("title") or item.get("name") or "Mídia")).strip()
            qualidade = str(item.get("qualidade") or "1080p FHD (DUBLADO 🇧🇷)").strip()

            if not url.startswith("http"):
                ignorados_invalidos += 1
                continue

            if "LEGENDADO" in qualidade.upper() and "DUBLADO" not in qualidade.upper():
                ignorados_invalidos += 1
                continue

            if tipo == "movie":
                ano = str(item.get("ano") or item.get("release_date") or "0000")[:4]
                nome_slug = re.sub(r'\W+', '_', titulo_base).lower()
                media_id = f"movie_{tmdb_id}_{nome_slug}_{ano}"
                titulo = f"{titulo_base} ({ano})" if ano and ano != "0000" else titulo_base
                tmdb_info = {
                    "id": tmdb_id,
                    "title": titulo_base,
                    "release_date": f"{ano}-01-01"
                }
            else:
                try:
                    season = int(item.get("season", 1))
                    episode = int(item.get("episode", 1))
                except Exception:
                    ignorados_invalidos += 1
                    continue

                ano = str(item.get("ano") or item.get("first_air_date") or "0000")[:4]
                media_id = f"tv_{tmdb_id}_s{season:02d}e{episode:02d}"
                titulo = f"{titulo_base} S{season:02d}E{episode:02d}"
                tmdb_info = {
                    "id": tmdb_id,
                    "name": titulo_base,
                    "season_number": season,
                    "episode_number": episode,
                    "first_air_date": f"{ano}-01-01"
                }

            if media_existe_ou_na_fila(media_id):
                ignorados_duplicados += 1
                continue

            adicionar_a_fila(
                media_id=media_id,
                tipo=tipo,
                tmdb_id=tmdb_id,
                titulo=titulo,
                ano=ano,
                qualidade=qualidade,
                url_fonte=url,
                tmdb_info=tmdb_info
            )
            adicionados += 1
            preview_itens.append({"titulo": titulo, "qualidade": qualidade, "status": "PENDING"})
            if tipo == "series" and tmdb_id and tmdb_id != "0":
                series_afetadas.add(str(tmdb_id))

        for sid in series_afetadas:
            _CACHE_STATUS_SERIES.pop(sid, None)

        if adicionados > 0:
            _registrar_previa(
                f"Importados {adicionados} item(ns) para a fila ({ignorados_duplicados} duplicado(s))",
                preview_itens
            )
            msg_notif = (
                f"📥 **[JellyBot Web] Importação de Links Concluída!**\n\n"
                f"✅ **Adicionados à fila:** `{adicionados}`\n"
                f"⏭️ **Ignorados (duplicados):** `{ignorados_duplicados}`\n"
                f"⚠️ **Ignorados (inválidos/não dublados):** `{ignorados_invalidos}`"
            )
            await notificar_telegram_admin(msg_notif)

        return web.json_response({
            "success": True,
            "adicionados": adicionados,
            "ignorados_duplicados": ignorados_duplicados,
            "ignorados_invalidos": ignorados_invalidos,
            "message": f"Importação concluída: {adicionados} adicionado(s), {ignorados_duplicados} duplicado(s)."
        })
    except json.JSONDecodeError:
        return web.json_response({"success": False, "message": "Arquivo JSON inválido ou malformado."}, status=400)
    except Exception as e:
        logger.error(f"❌ Erro ao importar lote JSON: {e}")
        return web.json_response({"success": False, "message": str(e)}, status=500)


async def api_add_season_queue(request):
    try:
        data = await request.json()
        tmdb_id = data.get("tmdb_id")
        season_num = int(data.get("season", 1))

        url_tmdb = f"https://api.themoviedb.org/3/tv/{tmdb_id}?api_key={Config.TMDB_API_KEY}&language=pt-BR"
        res_tv = requests.get(url_tmdb, timeout=10).json()

        url_season = f"https://api.themoviedb.org/3/tv/{tmdb_id}/season/{season_num}?api_key={Config.TMDB_API_KEY}&language=pt-BR"
        res_season = requests.get(url_season, timeout=10).json()
        episodes = res_season.get('episodes', [])

        if not episodes:
            return web.json_response({"success": False, "message": "Nenhum episódio encontrado na temporada."}, status=404)

        mapa_status = obter_mapa_status_midias()
        hoje_str = time.strftime("%Y-%m-%d")
        adicionados = 0
        ja_existentes = 0
        nao_lancados = 0
        preview_itens = []

        nome_limpo = re.sub(r'[\\/*?:"<>|]', "", str(res_tv.get("name", "Serie"))).strip()
        ano = str(res_tv.get("first_air_date", "0000"))[:4]

        for ep in sorted(episodes, key=lambda x: int(x.get("episode_number", 1))):
            if not _episodio_ja_lancado(ep, hoje_str):
                nao_lancados += 1
                continue

            ep_num = int(ep.get('episode_number', 1))
            media_id = f"tv_{tmdb_id}_s{season_num:02d}e{ep_num:02d}"

            if mapa_status.get(media_id) in ['COMPLETED', 'PROCESSING', 'PENDING'] or media_existe_ou_na_fila(media_id):
                ja_existentes += 1
                continue

            titulo = f"{nome_limpo} S{season_num:02d}E{ep_num:02d}"
            tmdb_info_ep = dict(res_tv)
            tmdb_info_ep['season_number'] = season_num
            tmdb_info_ep['episode_number'] = ep_num

            adicionar_a_fila(
                media_id, "series", tmdb_id, titulo, ano,
                "DUBLADO (Busca Automática)", "AUTO_SEARCH_DUBLADO", tmdb_info_ep
            )
            adicionados += 1
            preview_itens.append({"titulo": titulo, "qualidade": "DUBLADO (Busca Automática)", "status": "PENDING"})

        _CACHE_STATUS_SERIES.pop(str(tmdb_id), None)

        nome_serie = res_tv.get('name', 'Série')
        if adicionados > 0:
            _registrar_previa(
                f"{nome_serie} — Temporada {season_num}: {adicionados} episódio(s) na fila",
                preview_itens
            )

        msg_notif = (
            f"⚡ **[JellyBot Web] Temporada {season_num} adicionada à fila!**\n\n"
            f"📺 **Série:** `{nome_serie}`\n"
            f"📥 **Episódios na fila:** `{adicionados}`\n"
            f"✅ **Já existentes:** `{ja_existentes}`\n"
            f"🎧 **Filtro:** Apenas Dublado"
        )
        await notificar_telegram_admin(msg_notif)

        msg_res = f"Temporada {season_num}: {adicionados} episódios na fila!"
        if adicionados == 0 and nao_lancados > 0:
            msg_res = f"Temporada {season_num}: nenhum novo episódio lançado até hoje."

        return web.json_response({
            "success": True,
            "adicionados": adicionados,
            "ja_existentes": ja_existentes,
            "nao_lancados": nao_lancados,
            "message": msg_res
        })
    except Exception as e:
        logger.error(f"Erro ao adicionar temporada: {e}")
        return web.json_response({"success": False, "message": str(e)}, status=500)


async def api_toggle_queue_pause(request):
    global FILA_PAUSADA
    FILA_PAUSADA = not FILA_PAUSADA
    status_str = "PAUSADA ⏸️" if FILA_PAUSADA else "RODANDO ▶️"
    await notificar_telegram_admin(f"⚙️ **[JellyBot Web] Estado da Fila:** `{status_str}`")
    return web.json_response({"success": True, "fila_pausada": FILA_PAUSADA})


async def api_get_queue(request):
    fila = listar_fila()
    salvos = listar_midias()
    return web.json_response({
        "fila": fila,
        "salvos": salvos,
        "fila_pausada": FILA_PAUSADA,
        "em_execucao_id": _ITEM_ATUAL_ID,
        "ativos_reais": 1 if _ITEM_ATUAL_ID is not None else 0,
        "ultima_previa": _ULTIMA_PREVIA_ADICAO
    })


async def api_retry_queue(request):
    data = await request.json()
    item_id = data.get("id")
    resetar_item_fila(item_id)
    return web.json_response({"success": True})


async def api_delete_queue(request):
    data = await request.json()
    item_id = data.get("id")
    media_id = data.get("media_id")
    if item_id:
        remover_item_fila(item_id)
    if media_id:
        remover_midia(media_id)
        match = re.match(r"^tv_(\d+)_", str(media_id))
        if match:
            _CACHE_STATUS_SERIES.pop(match.group(1), None)
    return web.json_response({"success": True})


async def api_catalog_movies(request):
    api_key = Config.TMDB_API_KEY
    url = f"https://api.themoviedb.org/3/movie/now_playing?api_key={api_key}&language=pt-BR&page=1"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return web.json_response({"status": "success", "results": data.get("results", [])})
                return web.json_response({"status": "error", "results": []}, status=resp.status)
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def api_catalog_series(request):
    api_key = Config.TMDB_API_KEY
    url = f"https://api.themoviedb.org/3/tv/on_the_air?api_key={api_key}&language=pt-BR&page=1"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    return web.json_response({"status": "success", "results": data.get("results", [])})
                return web.json_response({"status": "error", "results": []}, status=resp.status)
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500)


async def api_series_continue(request):
    salvos = listar_midias("series")
    fila_itens = listar_fila()
    series_map = {}

    for item in salvos:
        if str(item.get("status")) != "COMPLETED":
            continue
        mid = item.get("media_id", "")
        match = re.match(r"tv_(\d+)_s(\d+)e(\d+)", mid)
        if match:
            tmdb_id, s_num, ep_num = match.groups()
            s_num, ep_num = int(s_num), int(ep_num)
            if tmdb_id not in series_map:
                series_map[tmdb_id] = {
                    "tmdb_id": tmdb_id,
                    "titulo": item.get("titulo", "").split(" S")[0],
                    "ultimo_s": s_num,
                    "ultimo_ep": ep_num
                }
            else:
                curr = series_map[tmdb_id]
                if (s_num > curr["ultimo_s"]) or (s_num == curr["ultimo_s"] and ep_num > curr["ultimo_ep"]):
                    curr["ultimo_s"] = s_num
                    curr["ultimo_ep"] = ep_num

    resultado = []
    api_key = Config.TMDB_API_KEY
    async with aiohttp.ClientSession() as session:
        for tmdb_id, info in series_map.items():
            try:
                url = f"https://api.themoviedb.org/3/tv/{tmdb_id}?api_key={api_key}&language=pt-BR"
                async with session.get(url, timeout=6) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        info["poster_path"] = data.get("poster_path")
                        info["nome"] = data.get("name", info["titulo"])
                        info["vote_average"] = data.get("vote_average", 0)
            except Exception:
                pass

            estado_info = await avaliar_estado_serie_tmdb(session, str(tmdb_id), salvos, fila_itens)
            info.update(estado_info)
            resultado.append(info)

    prioridade = {"NOVO_EPISODIO": 0, "PARCIAL": 1, "COMPLETA": 2, "NAO_BAIXADA": 3}
    resultado.sort(key=lambda x: prioridade.get(x.get("estado_serie"), 4))

    return web.json_response({"status": "success", "results": resultado})


# ==============================================================================
# 7. PAINEL WEB (/web)
# ==============================================================================
async def handle_web_app(request):
    html = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>JellyBot — Cinema & Automação</title>
    <link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🍿</text></svg>">
    <script src="https://cdn.tailwindcss.com"></script>
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
    <style>
        body { background-color: #0b1329; color: #f8fafc; font-family: system-ui, -apple-system, sans-serif; }
        .glass { background: rgba(23, 32, 54, 0.85); backdrop-filter: blur(12px); border: 1px solid rgba(255,255,255,0.08); }
        .glass-card { background: rgba(15, 23, 42, 0.75); border: 1px solid rgba(255,255,255,0.06); }
        .glass-card:hover { border-color: rgba(56, 189, 248, 0.4); transform: translateY(-2px); transition: all 0.2s ease; }
    </style>
</head>
<body class="min-h-screen pb-16">
    <nav class="glass sticky top-0 z-50 px-6 py-4 mb-8 flex flex-col md:flex-row justify-between items-center shadow-2xl gap-4">
        <div class="flex items-center space-x-3 cursor-pointer" onclick="voltarParaPesquisa()">
            <span class="text-3xl">🍿</span>
            <span class="text-xl font-black bg-gradient-to-r from-sky-400 via-blue-500 to-indigo-500 bg-clip-text text-transparent">JellyBot Web</span>
        </div>
        <div class="flex flex-wrap justify-center gap-2">
            <button type="button" onclick="mudarAba('search')" id="tab-search" class="px-4 py-2 rounded-xl font-bold transition bg-blue-600 text-white shadow-lg shadow-blue-500/20"><i class="fa-solid fa-house mr-2"></i>Início & Pesquisa</button>
            <button type="button" onclick="mudarAba('nextcloud')" id="tab-nextcloud" class="px-4 py-2 rounded-xl font-bold transition bg-slate-800 hover:bg-slate-700 text-slate-300"><i class="fa-solid fa-cloud mr-2"></i>Nextcloud & Temporada</button>
            <button type="button" onclick="mudarAba('queue')" id="tab-queue" class="px-4 py-2 rounded-xl font-bold transition bg-slate-800 hover:bg-slate-700 text-slate-300"><i class="fa-solid fa-list-check mr-2"></i>Fila & Status</button>
            <button type="button" onclick="mudarAba('library')" id="tab-library" class="px-4 py-2 rounded-xl font-bold transition bg-slate-800 hover:bg-slate-700 text-slate-300"><i class="fa-solid fa-film mr-2"></i>Biblioteca</button>
        </div>
    </nav>

    <div class="max-w-6xl mx-auto px-4">
        <div id="sec-search" class="space-y-8">
            <div class="glass p-6 rounded-2xl shadow-xl">
                <div class="flex flex-col md:flex-row gap-4">
                    <select id="search-type" class="bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 font-bold text-sky-400 focus:outline-none focus:border-sky-500">
                        <option value="movie">🎬 Filme</option>
                        <option value="tv">📺 Série</option>
                    </select>
                    <input type="text" id="search-input" placeholder="Digite o nome do filme ou série..." class="flex-1 bg-slate-900 border border-slate-700 rounded-xl px-5 py-3 text-white placeholder-slate-500 focus:outline-none focus:border-sky-500" oninput="checarLimpezaBusca()" onkeypress="if(event.key==='Enter') pesquisarTMDB()">
                    <button type="button" onclick="pesquisarTMDB()" class="bg-blue-600 hover:bg-blue-500 font-extrabold px-8 py-3 rounded-xl transition shadow-lg shadow-blue-600/30 flex items-center justify-center"><i class="fa-solid fa-search mr-2"></i>Buscar</button>
                </div>
            </div>

            <div id="home-dashboard" class="space-y-8">
                <div id="container-continue-series" class="hidden space-y-4">
                    <div class="flex items-center justify-between">
                        <h3 class="text-xl font-extrabold text-emerald-400 flex items-center gap-2">
                            <i class="fa-solid fa-play-circle"></i> Séries em Andamento / Continuar
                        </h3>
                        <span class="text-xs text-slate-400 font-semibold">Baseado no acervo local e lançamentos</span>
                    </div>
                    <div id="home-continue-grid" class="grid grid-cols-2 md:grid-cols-4 gap-6"></div>
                </div>

                <div class="space-y-4">
                    <h3 class="text-xl font-extrabold text-sky-400 flex items-center gap-2">
                        <i class="fa-solid fa-fire text-amber-400"></i> Filmes em Cartaz / Lançamentos
                    </h3>
                    <div id="home-movies-grid" class="grid grid-cols-2 md:grid-cols-4 gap-6"></div>
                </div>

                <div class="space-y-4">
                    <h3 class="text-xl font-extrabold text-indigo-400 flex items-center gap-2">
                        <i class="fa-solid fa-tv"></i> Séries Populares em Exibição
                    </h3>
                    <div id="home-series-grid" class="grid grid-cols-2 md:grid-cols-4 gap-6"></div>
                </div>
            </div>

            <div id="results-tmdb" class="hidden grid grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-6"></div>
        </div>

        <div id="sec-nextcloud" class="hidden space-y-6">
            <div class="glass p-6 rounded-3xl space-y-4 border border-amber-500/30">
                <div class="flex flex-wrap items-center justify-between gap-2">
                    <div>
                        <h2 class="text-xl font-extrabold text-amber-400 flex items-center gap-2">
                            <i class="fa-solid fa-bolt"></i> Coletor de Temporadas (FrostStream direto na VPS)
                        </h2>
                        <p class="text-xs text-slate-400 mt-1">
                            Atualize o link do FrostStream e colete intervalos de temporadas (ex: <code class="text-slate-200">1-4</code>) direto para a fila.
                        </p>
                    </div>
                    <a id="frost-configure-link" href="https://froststream.cloutteam.com/configure" target="_blank" rel="noopener noreferrer" class="text-xs font-bold text-sky-400 underline">Abrir /configure</a>
                </div>
                <div class="flex flex-col md:flex-row gap-3">
                    <input type="text" id="frost-url-input" placeholder="https://froststream.cloutteam.com/usr_.../manifest.json" class="flex-1 bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-amber-500">
                    <button type="button" onclick="salvarFrostStream()" class="bg-amber-500 hover:bg-amber-400 text-slate-950 font-extrabold text-xs px-5 py-3 rounded-xl transition">Salvar &amp; Testar Link</button>
                </div>
                <div class="grid grid-cols-1 md:grid-cols-4 gap-3">
                    <input type="text" id="frost-tmdb-id" placeholder="TMDB ID (ex: 86831)" class="bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-amber-500">
                    <input type="text" id="frost-seasons" value="1" placeholder="Temporadas (ex: 3 ou 1-4)" class="bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-amber-500">
                    <input type="number" id="frost-ep-inicio" min="1" value="1" class="bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-amber-500">
                    <button type="button" onclick="iniciarColetaFrostStream()" class="bg-blue-600 hover:bg-blue-500 text-white font-extrabold text-xs px-5 py-3 rounded-xl transition">Coletar na Fila</button>
                </div>
                <p id="frost-job-status" class="text-xs font-mono text-slate-300"></p>
            </div>

            <div class="glass p-6 rounded-3xl space-y-5 border border-sky-500/20">
                <div>
                    <h2 class="text-xl font-extrabold text-sky-400 flex items-center gap-2">
                        <i class="fa-solid fa-cloud-arrow-up"></i> Envio Unitário via Link do Nextcloud
                    </h2>
                    <p class="text-xs text-slate-400 mt-1">
                        Cole o link público ou direto do arquivo no Nextcloud. A VPS baixa o arquivo, envia para o Telegram Storage, gera o <code class="text-slate-200">.strm</code> e atualiza o Jellyfin.
                    </p>
                </div>

                <div class="grid grid-cols-1 md:grid-cols-3 gap-4">
                    <div>
                        <label class="block text-xs font-bold text-slate-300 mb-1.5">Tipo de Mídia</label>
                        <select id="nc-tipo" onchange="alternarCamposNextcloud()" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm font-bold text-sky-400 focus:outline-none focus:border-sky-500">
                            <option value="tv">📺 Série / Episódio</option>
                            <option value="movie">🎬 Filme</option>
                        </select>
                    </div>

                    <div>
                        <label class="block text-xs font-bold text-slate-300 mb-1.5">Título no TMDB / Jellyfin</label>
                        <input type="text" id="nc-titulo" placeholder="Ex: Cyberpunk Mercenários" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-sky-500">
                    </div>

                    <div>
                        <label class="block text-xs font-bold text-slate-300 mb-1.5">TMDB ID (opcional)</label>
                        <input type="text" id="nc-tmdb-id" placeholder="Ex: 105248" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-sky-500">
                    </div>
                </div>

                <div id="nc-tv-fields" class="grid grid-cols-1 sm:grid-cols-3 gap-4">
                    <div>
                        <label class="block text-xs font-bold text-slate-300 mb-1.5">Temporada</label>
                        <input type="number" id="nc-season" min="1" value="1" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-sky-500">
                    </div>
                    <div>
                        <label class="block text-xs font-bold text-slate-300 mb-1.5">Episódio</label>
                        <input type="number" id="nc-episode" min="1" value="1" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-sky-500">
                    </div>
                    <div>
                        <label class="block text-xs font-bold text-slate-300 mb-1.5">Ano (opcional)</label>
                        <input type="text" id="nc-ano" placeholder="Ex: 2022" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-sky-500">
                    </div>
                </div>

                <div id="nc-movie-fields" class="hidden grid-cols-1 sm:grid-cols-2 gap-4">
                    <div>
                        <label class="block text-xs font-bold text-slate-300 mb-1.5">Ano do Filme (opcional)</label>
                        <input type="text" id="nc-ano-movie" placeholder="Ex: 2024" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-sky-500">
                    </div>
                </div>

                <div class="grid grid-cols-1 md:grid-cols-3 gap-4">
                    <div class="md:col-span-2">
                        <label class="block text-xs font-bold text-slate-300 mb-1.5">Link do Nextcloud</label>
                        <input type="text" id="nc-url" placeholder="https://seu-nextcloud.com/s/TOKEN ou .../download" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-sky-500">
                    </div>
                    <div>
                        <label class="block text-xs font-bold text-slate-300 mb-1.5">Qualidade / Áudio</label>
                        <input type="text" id="nc-qualidade" value="1080p FHD (DUBLADO 🇧🇷) [Nextcloud]" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-sky-500">
                    </div>
                </div>

                <div class="flex flex-wrap items-center justify-between gap-3 pt-2">
                    <span class="text-xs text-slate-400">
                        <i class="fa-solid fa-circle-info text-sky-400 mr-1"></i>
                        Links públicos no formato <code class="text-slate-200">/s/&lt;token&gt;</code> recebem <code class="text-slate-200">/download</code> automaticamente.
                    </span>
                    <button type="button" id="btn-enviar-nextcloud" onclick="enviarLinkNextcloud()" class="bg-emerald-600 hover:bg-emerald-500 text-white font-extrabold text-xs px-6 py-3 rounded-xl transition shadow-lg shadow-emerald-600/20 flex items-center gap-2">
                        <i class="fa-solid fa-paper-plane"></i> Enviar para Fila da VPS
                    </button>
                </div>
            </div>

            <div class="glass p-6 rounded-3xl space-y-5 border border-indigo-500/30">
                <div>
                    <h2 class="text-xl font-extrabold text-indigo-400 flex items-center gap-2">
                        <i class="fa-solid fa-layer-group"></i> Catalogador &amp; Upload de Temporada em Lote
                    </h2>
                    <p class="text-xs text-slate-400 mt-1">
                        Cole vários links/arquivos de uma temporada (um por linha). A aplicação separa <code class="text-slate-200">SxxEyy</code>, ordena na sequência correta, cataloga no TMDB e ignora episódios já baixados ou na fila.
                    </p>
                </div>

                <div class="grid grid-cols-1 md:grid-cols-4 gap-4">
                    <div>
                        <label class="block text-xs font-bold text-slate-300 mb-1.5">TMDB ID da Série</label>
                        <input type="text" id="batch-tmdb-id" placeholder="Ex: 105248" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-indigo-500">
                    </div>
                    <div>
                        <label class="block text-xs font-bold text-slate-300 mb-1.5">Título da Série</label>
                        <input type="text" id="batch-titulo" placeholder="Ex: Cyberpunk Mercenários" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-indigo-500">
                    </div>
                    <div>
                        <label class="block text-xs font-bold text-slate-300 mb-1.5">Filtrar Temporada (opcional)</label>
                        <input type="number" id="batch-season" min="1" placeholder="Ex: 2" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-indigo-500">
                    </div>
                    <div>
                        <label class="block text-xs font-bold text-slate-300 mb-1.5">Qualidade / Origem</label>
                        <input type="text" id="batch-qualidade" value="1080p FHD (DUBLADO 🇧🇷) [Nextcloud]" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white focus:outline-none focus:border-indigo-500">
                    </div>
                </div>

                <div>
                    <label class="block text-xs font-bold text-slate-300 mb-1.5">Lista de Episódios / URLs (um por linha)</label>
                    <textarea id="batch-linhas" rows="6" placeholder="S02E01 | https://163.176.54.117:10443/s/TOKEN1&#10;S02E02 | https://163.176.54.117:10443/s/TOKEN2&#10;https://exemplo.com/Serie.S02E03.1080p.mp4" class="w-full bg-slate-900 border border-slate-700 rounded-xl px-4 py-3 text-xs font-mono text-white focus:outline-none focus:border-indigo-500"></textarea>
                </div>

                <div class="flex justify-end">
                    <button type="button" id="btn-enviar-lote-temporada" onclick="enviarLoteTemporada()" class="bg-indigo-600 hover:bg-indigo-500 text-white font-extrabold text-xs px-6 py-3 rounded-xl transition shadow-lg shadow-indigo-600/20 flex items-center gap-2">
                        <i class="fa-solid fa-wand-magic-sparkles"></i> Catalogar e Enfileirar Temporada
                    </button>
                </div>
            </div>
        </div>

        <div id="sec-detail" class="hidden space-y-6">
            <button type="button" onclick="voltarParaPesquisa()" class="bg-slate-800 hover:bg-slate-700 text-sky-400 font-bold px-4 py-2 rounded-xl border border-slate-700 text-xs flex items-center gap-2 w-max">
                <i class="fa-solid fa-arrow-left"></i> Voltar
            </button>

            <div id="detail-header" class="glass p-6 rounded-3xl flex flex-col md:flex-row gap-6 items-start"></div>

            <div id="detail-tv-content" class="hidden space-y-6">
                <div class="flex flex-col sm:flex-row justify-between items-start sm:items-center gap-4 glass p-4 rounded-2xl">
                    <div class="flex items-center space-x-3 overflow-x-auto w-full sm:w-auto pb-1" id="season-tabs"></div>
                    <button type="button" id="btn-download-season" onclick="baixarTemporadaCompleta()" class="w-full sm:w-auto bg-gradient-to-r from-emerald-600 to-teal-600 hover:from-emerald-500 hover:to-teal-500 text-white font-extrabold text-xs px-5 py-3 rounded-xl transition shadow-lg shadow-emerald-600/20 whitespace-nowrap flex items-center justify-center gap-2">
                        <i class="fa-solid fa-bolt text-amber-300"></i> Baixar Temporada Completa (Dublado)
                    </button>
                </div>
                <div id="episodes-grid" class="grid grid-cols-1 md:grid-cols-2 gap-4"></div>
            </div>

            <div id="detail-movie-content" class="hidden space-y-4 glass p-6 rounded-3xl">
                <h3 class="text-lg font-extrabold text-sky-400 mb-2"><i class="fa-solid fa-cloud-arrow-down mr-2"></i>Opções de Download e Fontes</h3>
                <div id="movie-sources-list" class="space-y-3"></div>
            </div>
        </div>

        <div id="sec-queue" class="hidden space-y-4">
            <div class="glass p-4 rounded-2xl flex flex-col lg:flex-row justify-between items-center gap-4">
                <div class="flex items-center gap-3 w-full lg:w-auto justify-between lg:justify-start">
                    <h2 class="text-xl font-extrabold text-slate-100 flex items-center gap-2"><i class="fa-solid fa-list-check text-sky-400"></i> Fila de Automação</h2>
                    <span id="queue-status-badge" class="text-xs px-3 py-1 rounded-full font-bold"></span>
                </div>

                <div class="flex flex-wrap bg-slate-900 p-1.5 rounded-2xl border border-slate-800 gap-1 text-xs font-bold w-full lg:w-auto justify-center">
                    <button type="button" onclick="filtrarFila('active')" id="q-filter-active" class="px-4 py-2 rounded-xl transition bg-sky-600 text-white">⏳ Em Fila</button>
                    <button type="button" onclick="filtrarFila('completed')" id="q-filter-completed" class="px-4 py-2 rounded-xl transition text-slate-400 hover:text-white">✅ Concluídos</button>
                    <button type="button" onclick="filtrarFila('failed')" id="q-filter-failed" class="px-4 py-2 rounded-xl transition text-slate-400 hover:text-white">❌ Erros</button>
                    <button type="button" onclick="filtrarFila('grouped')" id="q-filter-grouped" class="px-4 py-2 rounded-xl transition text-slate-400 hover:text-white">📂 Por Título</button>
                </div>

                <div class="flex flex-wrap items-center gap-2 w-full lg:w-auto justify-center lg:justify-end">
                    <input type="file" id="import-json-input" accept=".json,application/json" class="hidden" onchange="importarLinksJSON(this)">
                    <button type="button" onclick="document.getElementById('import-json-input').click()" class="px-4 py-2.5 rounded-xl font-extrabold text-xs transition flex items-center gap-2 bg-indigo-600 hover:bg-indigo-500 text-white shadow-lg shadow-indigo-600/20">
                        <i class="fa-solid fa-file-import"></i> Importar JSON
                    </button>
                    <button type="button" id="btn-toggle-pause" onclick="alternarPausaFila()" class="px-5 py-2.5 rounded-xl font-extrabold text-xs transition flex items-center gap-2 shadow-lg">
                    </button>
                </div>
            </div>

            <div id="preview-panel" class="grid grid-cols-1 lg:grid-cols-2 gap-4"></div>

            <div id="queue-list" class="space-y-4"></div>
        </div>

        <div id="sec-library" class="hidden space-y-6">
            <div class="flex flex-col sm:flex-row justify-between items-start sm:items-center gap-4">
                <h2 class="text-xl font-extrabold text-slate-100 flex items-center gap-2">
                    <i class="fa-solid fa-film text-emerald-400"></i> Mídias Ativas no Jellyfin
                </h2>
                <div class="flex flex-wrap items-center gap-3 w-full sm:w-auto justify-between">
                    <div class="flex bg-slate-900 p-1.5 rounded-2xl border border-slate-800 gap-1 text-xs font-bold">
                        <button type="button" onclick="filtrarBiblioteca('all')" id="lib-filter-all" class="px-4 py-2 rounded-xl transition bg-sky-600 text-white">Todos</button>
                        <button type="button" onclick="filtrarBiblioteca('movie')" id="lib-filter-movie" class="px-4 py-2 rounded-xl transition text-slate-400 hover:text-white">🎬 Filmes</button>
                        <button type="button" onclick="filtrarBiblioteca('series')" id="lib-filter-series" class="px-4 py-2 rounded-xl transition text-slate-400 hover:text-white">📺 Séries</button>
                    </div>
                </div>
            </div>

            <div id="library-list" class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4"></div>
        </div>
    </div>

    <div id="ep-sources-modal" class="hidden fixed inset-0 z-50 bg-black/80 backdrop-blur-sm flex items-center justify-center p-4">
        <div class="glass p-6 rounded-3xl max-w-2xl w-full border border-sky-500/30 space-y-4 max-h-[90vh] overflow-y-auto">
            <div class="flex justify-between items-center border-b border-slate-700/60 pb-3">
                <div class="flex items-center gap-3">
                    <h3 id="ep-sources-title" class="text-lg font-extrabold text-sky-400"></h3>
                    <button type="button" onclick="recarregarFontesEp()" title="Buscar novamente" class="bg-slate-800 hover:bg-slate-700 text-sky-400 text-xs px-3 py-1.5 rounded-xl border border-slate-700 transition flex items-center gap-1.5">
                        <i class="fa-solid fa-rotate-right"></i> Recarregar
                    </button>
                </div>
                <button type="button" onclick="fecharModalEp()" class="text-slate-400 hover:text-white text-2xl font-bold">&times;</button>
            </div>
            <div id="ep-sources-list" class="space-y-2"></div>
            <div class="pt-4 border-t border-slate-700/60">
                <p class="text-xs font-bold text-slate-400 mb-2">Ou cole um Link Direto de Vídeo (HTTP/MP4):</p>
                <div class="flex gap-2">
                    <input type="text" id="ep-manual-url" placeholder="http://servidor.com/video.mp4" class="flex-1 bg-slate-900 border border-slate-700 rounded-xl px-4 py-2 text-sm text-white focus:outline-none focus:border-sky-500">
                    <button type="button" onclick="adicionarManualEp()" class="bg-emerald-600 hover:bg-emerald-500 text-xs font-bold px-4 py-2 rounded-xl shadow-lg whitespace-nowrap">➕ Link Manual</button>
                </div>
            </div>
        </div>
    </div>

    <div id="toast-container" class="fixed bottom-5 right-5 z-50 flex flex-col gap-2 pointer-events-none"></div>

    <script>
        let currentDetailMedia = null;
        let currentSelectedEp = null;
        let currentSelectedSeason = 1;
        let isQueuePaused = false;
        let lastQueueState = {};
        let filtroBibliotecaAtual = 'all';
        let filtroFilaAtual = 'active';
        let frostPollTimer = null;
        const LIMITE_FILA_TELA = 20;
        const LIMITE_BIBLIOTECA_TELA = 36;

        function escaparJs(str) {
            return String(str || '').replace(/\\\\/g, '\\\\\\\\').replace(/'/g, "\\\\'").replace(/"/g, '&quot;');
        }

        async function carregarFrostStream() {
            try {
                const r = await fetch('/api/addon/froststream').then(x => x.json());
                if (r.url) document.getElementById('frost-url-input').value = r.manifest_url || r.url;
                if (r.configure_url) document.getElementById('frost-configure-link').href = r.configure_url;
                const st = await fetch('/api/collector/seasons/status').then(x => x.json());
                if (st && st.status && st.status !== 'idle') {
                    const el = document.getElementById('frost-job-status');
                    el.textContent = `[${st.status}] ${st.atual || ''} | +${st.adicionados || 0} na fila | dup: ${st.pulados_existentes || 0} | sem fonte: ${st.pulados_sem_fonte || 0}`;
                    if (st.status === 'running') acompanharColetaFrostStream();
                }
            } catch (e) {}
        }

        async function salvarFrostStream() {
            const url = document.getElementById('frost-url-input').value.trim();
            if (!url) return showToast('Informe o link do FrostStream!', 'warning');
            try {
                const r = await fetch('/api/addon/froststream', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ url })
                }).then(x => x.json());
                showToast(r.message || 'Atualizado', r.manifest_ok ? 'success' : 'warning');
                if (r.manifest_url) document.getElementById('frost-url-input').value = r.manifest_url;
            } catch (e) {
                showToast(`❌ Erro ao salvar FrostStream: ${e}`, 'error');
            }
        }

        async function iniciarColetaFrostStream() {
            const tmdb_id = document.getElementById('frost-tmdb-id').value.trim();
            const temporadas = document.getElementById('frost-seasons').value.trim() || '1';
            const ep_inicio = parseInt(document.getElementById('frost-ep-inicio').value || '1', 10);
            const addon_url = document.getElementById('frost-url-input').value.trim();
            if (!tmdb_id) return showToast('Informe o TMDB ID da série!', 'warning');

            try {
                const r = await fetch('/api/collector/seasons', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ tmdb_id, temporadas, ep_inicio, apenas_dublado: true, addon_url })
                }).then(x => x.json());
                showToast(r.message || 'Coleta iniciada', r.success ? 'success' : 'error');
                if (r.success) acompanharColetaFrostStream();
            } catch (e) {
                showToast(`❌ Erro ao iniciar coleta: ${e}`, 'error');
            }
        }

        function acompanharColetaFrostStream() {
            const el = document.getElementById('frost-job-status');
            if (frostPollTimer) clearInterval(frostPollTimer);
            frostPollTimer = setInterval(async () => {
                try {
                    const st = await fetch('/api/collector/seasons/status').then(x => x.json());
                    el.textContent = `[${st.status}] ${st.atual || ''} | +${st.adicionados || 0} na fila | dup: ${st.pulados_existentes || 0} | sem fonte: ${st.pulados_sem_fonte || 0}`;
                    if (st.status === 'done' || st.status === 'error' || st.status === 'idle') {
                        clearInterval(frostPollTimer);
                        frostPollTimer = null;
                        if (st.status === 'done') atualizarFilaEBiblioteca();
                    }
                } catch (e) {}
            }, 2000);
        }

        function alternarCamposNextcloud() {
            const tipo = document.getElementById('nc-tipo').value;
            const tvFields = document.getElementById('nc-tv-fields');
            const movieFields = document.getElementById('nc-movie-fields');
            if (tipo === 'movie') {
                tvFields.classList.add('hidden');
                movieFields.classList.remove('hidden');
                movieFields.classList.add('grid');
            } else {
                movieFields.classList.add('hidden');
                movieFields.classList.remove('grid');
                tvFields.classList.remove('hidden');
            }
        }

        async function enviarLinkNextcloud() {
            const urlNextcloud = document.getElementById('nc-url').value.trim();
            const tipo = document.getElementById('nc-tipo').value;
            const titulo = document.getElementById('nc-titulo').value.trim();
            const tmdbId = document.getElementById('nc-tmdb-id').value.trim() || '0';
            const season = parseInt(document.getElementById('nc-season').value || '1', 10);
            const episode = parseInt(document.getElementById('nc-episode').value || '1', 10);
            const ano = (tipo === 'movie'
                ? document.getElementById('nc-ano-movie').value
                : document.getElementById('nc-ano').value).trim() || '0000';
            const qualidade = document.getElementById('nc-qualidade').value.trim() || '1080p FHD (DUBLADO 🇧🇷) [Nextcloud]';

            if (!urlNextcloud) {
                return showToast('Cole o link do Nextcloud antes de enviar!', 'warning');
            }

            const btn = document.getElementById('btn-enviar-nextcloud');
            const textoOriginal = btn.innerHTML;
            btn.disabled = true;
            btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Enviando...';

            try {
                const res = await fetch('/api/nextcloud/add', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        url_nextcloud: urlNextcloud,
                        tipo,
                        titulo,
                        tmdb_id: tmdbId,
                        season,
                        episode,
                        ano,
                        qualidade
                    })
                }).then(r => r.json());

                if (res.success) {
                    showToast(`✅ ${res.message}`, 'success');
                    document.getElementById('nc-url').value = '';
                    filtrarFila('active');
                    mudarAba('queue');
                } else {
                    showToast(`❌ ${res.message || 'Erro ao adicionar via Nextcloud'}`, 'error');
                }
            } catch (e) {
                showToast(`❌ Erro de rede: ${e}`, 'error');
            } finally {
                btn.disabled = false;
                btn.innerHTML = textoOriginal;
            }
        }

        async function enviarLoteTemporada() {
            const tmdbId = document.getElementById('batch-tmdb-id').value.trim();
            const titulo = document.getElementById('batch-titulo').value.trim();
            const season = document.getElementById('batch-season').value.trim();
            const qualidade = document.getElementById('batch-qualidade').value.trim() || '1080p FHD (DUBLADO 🇧🇷) [Nextcloud]';
            const linhas = document.getElementById('batch-linhas').value;

            if (!linhas.trim()) {
                return showToast('Cole ao menos uma linha com episódio e URL!', 'warning');
            }
            if (!tmdbId && !titulo) {
                return showToast('Informe o TMDB ID ou o Título da série!', 'warning');
            }

            const btn = document.getElementById('btn-enviar-lote-temporada');
            const textoOriginal = btn.innerHTML;
            btn.disabled = true;
            btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Catalogando...';

            try {
                const res = await fetch('/api/season/import-batch', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        tmdb_id: tmdbId,
                        titulo,
                        season,
                        qualidade,
                        linhas
                    })
                }).then(r => r.json());

                if (res.success) {
                    showToast(`✅ ${res.message}`, 'success');
                    document.getElementById('batch-linhas').value = '';
                    filtrarFila('active');
                    mudarAba('queue');
                } else {
                    showToast(`❌ ${res.message || 'Erro ao catalogar temporada'}`, 'error');
                }
            } catch (e) {
                showToast(`❌ Erro de rede: ${e}`, 'error');
            } finally {
                btn.disabled = false;
                btn.innerHTML = textoOriginal;
            }
        }

        function renderBadgeSerie(estado, novosDisponiveis = 0) {
            if (estado === 'COMPLETA') {
                return '<span class="bg-emerald-500 text-slate-950 font-black text-[10px] px-2.5 py-1 rounded-full shadow-lg"><i class="fa-solid fa-check-double mr-1"></i>SÉRIE COMPLETA</span>';
            }
            if (estado === 'NOVO_EPISODIO') {
                const qtd = novosDisponiveis > 0 ? ` (${novosDisponiveis})` : '';
                return `<span class="bg-amber-400 text-slate-950 font-black text-[10px] px-2.5 py-1 rounded-full shadow-lg animate-pulse"><i class="fa-solid fa-sparkles mr-1"></i>EPISÓDIO NOVO${qtd}</span>`;
            }
            if (estado === 'PARCIAL') {
                return '<span class="bg-sky-500 text-slate-950 font-black text-[10px] px-2.5 py-1 rounded-full shadow-lg"><i class="fa-solid fa-clock mr-1"></i>EM ANDAMENTO</span>';
            }
            return '';
        }

        function showToast(mensagem, tipo = 'info') {
            const container = document.getElementById('toast-container');
            if(!container) return;

            const toast = document.createElement('div');
            let icon = 'fa-circle-info text-sky-400';
            let border = 'border-sky-500/40';

            if (tipo === 'success') { icon = 'fa-circle-check text-emerald-400'; border = 'border-emerald-500/40'; }
            if (tipo === 'warning') { icon = 'fa-bell text-amber-400'; border = 'border-amber-500/40'; }
            if (tipo === 'error') { icon = 'fa-triangle-exclamation text-rose-400'; border = 'border-rose-500/40'; }

            toast.className = `pointer-events-auto glass px-4 py-3 rounded-2xl shadow-2xl border ${border} flex items-center gap-3 text-sm text-white font-bold transform translate-y-4 opacity-0 transition-all duration-300 max-w-md`;
            toast.innerHTML = `<i class="fa-solid ${icon} text-lg"></i> <span>${mensagem}</span>`;

            container.appendChild(toast);

            requestAnimationFrame(() => {
                toast.classList.remove('translate-y-4', 'opacity-0');
            });

            setTimeout(() => {
                toast.classList.add('translate-y-4', 'opacity-0');
                setTimeout(() => toast.remove(), 300);
            }, 4000);
        }

        async function importarLinksJSON(inputEl) {
            const file = inputEl.files && inputEl.files[0];
            if (!file) return;

            const formData = new FormData();
            formData.append('file', file);

            showToast(`📤 Importando ${file.name}...`, 'info');
            try {
                const res = await fetch('/api/import-links', {
                    method: 'POST',
                    body: formData
                }).then(r => r.json());

                if (res.success) {
                    showToast(`✅ ${res.message}`, 'success');
                    filtrarFila('active');
                    atualizarFilaEBiblioteca();
                } else {
                    showToast(`❌ ${res.message || 'Falha ao importar JSON'}`, 'error');
                }
            } catch (e) {
                showToast(`❌ Erro de rede ao importar: ${e}`, 'error');
            } finally {
                inputEl.value = '';
            }
        }

        async function monitorarNotificacoesFila() {
            if (document.hidden) return;
            const secQueue = document.getElementById('sec-queue');
            const secLib = document.getElementById('sec-library');
            if ((secQueue && !secQueue.classList.contains('hidden')) || (secLib && !secLib.classList.contains('hidden'))) {
                return;
            }
            try {
                const data = await fetch('/api/queue').then(r => r.json());
                processarNotificacoesFila(data);
            } catch (e) {}
        }

        function processarNotificacoesFila(data) {
            (data.fila || []).forEach(item => {
                const prevStatus = lastQueueState[item.id];
                if (prevStatus && prevStatus !== item.status) {
                    if (item.status === 'PROCESSING') {
                        showToast(`🚀 Download iniciado: ${item.titulo}`, 'warning');
                    } else if (item.status === 'COMPLETED') {
                        showToast(`🎉 Concluído: ${item.titulo}`, 'success');
                    } else if (item.status === 'FAILED') {
                        showToast(`❌ Falha: ${item.titulo}`, 'error');
                    }
                }
                lastQueueState[item.id] = item.status;
            });
        }

        function mudarAba(t) {
            ['search', 'nextcloud', 'detail', 'queue', 'library'].forEach(s => {
                const el = document.getElementById('sec-' + s);
                if (el) el.classList.add('hidden');
                const btn = document.getElementById('tab-' + s);
                if (btn) btn.className = 'px-4 py-2 rounded-xl font-bold transition bg-slate-800 hover:bg-slate-700 text-slate-300';
            });
            const sec = document.getElementById('sec-' + t);
            if (sec) sec.classList.remove('hidden');
            const activeBtn = document.getElementById('tab-' + t);
            if (activeBtn) activeBtn.className = 'px-4 py-2 rounded-xl font-bold transition bg-blue-600 text-white shadow-lg shadow-blue-500/20';

            if (t === 'search') carregarDashboardHome();
            if (t === 'nextcloud') carregarFrostStream();
            if (t === 'queue' || t === 'library') {
                atualizarFilaEBiblioteca();
            }
        }

        window.tab = mudarAba;

        function voltarParaPesquisa() {
            mudarAba('search');
            document.getElementById('search-input').value = '';
            checarLimpezaBusca();
        }

        function checarLimpezaBusca() {
            const q = document.getElementById('search-input').value.trim();
            if (!q) {
                document.getElementById('results-tmdb').classList.add('hidden');
                document.getElementById('home-dashboard').classList.remove('hidden');
            }
        }

        async function carregarDashboardHome() {
            const renderCatalogo = async (endpoint, gridId, tipo) => {
                try {
                    const res = await fetch(endpoint).then(r => r.json());
                    if (!res.results) return;
                    let html = '';
                    res.results.slice(0, 8).forEach(item => {
                        const tit = item.title || item.name;
                        const poster = item.poster_path ? `https://image.tmdb.org/t/p/w500${item.poster_path}` : 'https://via.placeholder.com/300x450';
                        html += `
                        <div onclick="abrirDetalhes('${item.id}', '${tipo}')" class="glass-card rounded-2xl overflow-hidden cursor-pointer group">
                            <img src="${poster}" class="w-full h-64 object-cover group-hover:scale-105 transition duration-300">
                            <div class="p-3 bg-slate-950/80">
                                <h4 class="font-bold text-xs text-white line-clamp-1">${tit}</h4>
                                <p class="text-[10px] text-slate-400 mt-0.5">⭐ ${item.vote_average ? item.vote_average.toFixed(1) : 'N/A'}</p>
                            </div>
                        </div>`;
                    });
                    document.getElementById(gridId).innerHTML = html;
                } catch (e) {}
            };

            const renderContinuarSeries = async () => {
                try {
                    const resCont = await fetch('/api/series/continue').then(r => r.json());
                    if (resCont.results && resCont.results.length > 0) {
                        let hC = '';
                        resCont.results.forEach(item => {
                            const poster = item.poster_path ? `https://image.tmdb.org/t/p/w500${item.poster_path}` : 'https://via.placeholder.com/300x450';
                            const ultEpText = `S${String(item.ultimo_s).padStart(2,'0')}E${String(item.ultimo_ep).padStart(2,'0')}`;
                            const estado = item.estado_serie || 'PARCIAL';
                            const badge = renderBadgeSerie(estado, item.novos_disponiveis || 0);

                            let acaoBtn = '';
                            if (estado === 'COMPLETA') {
                                acaoBtn = `
                                <button type="button" class="w-full bg-emerald-950/80 text-emerald-300 border border-emerald-500/30 font-extrabold text-[11px] py-1.5 rounded-lg mt-2 flex items-center justify-center gap-1">
                                    <i class="fa-solid fa-check-double text-[10px]"></i> Série Completa
                                </button>`;
                            } else if (estado === 'NOVO_EPISODIO') {
                                acaoBtn = `
                                <button type="button" class="w-full bg-amber-500 hover:bg-amber-400 text-slate-950 font-black text-[11px] py-1.5 rounded-lg mt-2 transition flex items-center justify-center gap-1">
                                    <i class="fa-solid fa-sparkles text-[10px]"></i> Baixar Novo Episódio
                                </button>`;
                            } else {
                                acaoBtn = `
                                <button type="button" class="w-full bg-emerald-600 hover:bg-emerald-500 text-white font-extrabold text-[11px] py-1.5 rounded-lg mt-2 transition flex items-center justify-center gap-1">
                                    <i class="fa-solid fa-play text-[9px]"></i> Continuar Série
                                </button>`;
                            }

                            hC += `
                            <div onclick="abrirDetalhes('${item.tmdb_id}', 'tv')" class="glass-card rounded-2xl overflow-hidden cursor-pointer group relative border border-emerald-500/30">
                                <div class="absolute top-2 right-2 z-10">${badge}</div>
                                <img src="${poster}" class="w-full h-64 object-cover group-hover:scale-105 transition duration-300">
                                <div class="p-3 bg-slate-950/80">
                                    <h4 class="font-bold text-xs text-white line-clamp-1">${item.nome}</h4>
                                    <p class="text-[10px] text-slate-400 mt-0.5">Último salvo: ${ultEpText} (${item.total_baixados || 0}/${item.total_lancados || '?'})</p>
                                    ${acaoBtn}
                                </div>
                            </div>`;
                        });
                        document.getElementById('home-continue-grid').innerHTML = hC;
                        document.getElementById('container-continue-series').classList.remove('hidden');
                    } else {
                        document.getElementById('container-continue-series').classList.add('hidden');
                    }
                } catch (e) {
                    console.error("Erro ao carregar séries em andamento:", e);
                }
            };

            await Promise.all([
                renderCatalogo('/api/catalog/movies', 'home-movies-grid', 'movie'),
                renderCatalogo('/api/catalog/series', 'home-series-grid', 'tv')
            ]);
            renderContinuarSeries();
        }

        async function pesquisarTMDB() {
            const q = document.getElementById('search-input').value.trim();
            const tipo = document.getElementById('search-type').value;
            if(!q) return;

            document.getElementById('home-dashboard').classList.add('hidden');
            const elRes = document.getElementById('results-tmdb');
            elRes.classList.remove('hidden');
            elRes.innerHTML = '<div class="col-span-4 text-center py-12 text-sky-400 font-bold"><i class="fa-solid fa-spinner fa-spin text-2xl mb-2 block"></i>Consultando TMDB...</div>';

            const res = await fetch(`/api/search?q=${encodeURIComponent(q)}&tipo=${tipo}`).then(r => r.json());

            let html = '';
            res.forEach(item => {
                const tit = item.title || item.name;
                const ano = (item.release_date || item.first_air_date || '0000').substring(0,4);
                const poster = item.poster_path ? `https://image.tmdb.org/t/p/w500${item.poster_path}` : 'https://via.placeholder.com/300x450?text=Sem+Capa';

                let badge = '';
                if (tipo === 'tv') {
                    badge = renderBadgeSerie(item.estado_serie, item.novos_disponiveis || 0);
                    if (!badge && item.status_local) {
                        badge = '<span class="bg-sky-500 text-slate-950 font-black text-[10px] px-2.5 py-1 rounded-full shadow-lg"><i class="fa-solid fa-clock mr-1"></i>NA FILA</span>';
                    }
                } else {
                    if(item.status_local === 'COMPLETED') {
                        badge = '<span class="bg-emerald-500 text-slate-950 font-black text-[10px] px-2.5 py-1 rounded-full shadow-lg"><i class="fa-solid fa-check mr-1"></i>BAIXADO</span>';
                    } else if(item.status_local) {
                        badge = '<span class="bg-sky-500 text-slate-950 font-black text-[10px] px-2.5 py-1 rounded-full shadow-lg"><i class="fa-solid fa-clock mr-1"></i>NA FILA</span>';
                    }
                }

                html += `
                <div onclick="abrirDetalhes('${item.id}', '${tipo}')" class="glass-card rounded-2xl overflow-hidden shadow-xl flex flex-col justify-between cursor-pointer relative group">
                    ${badge ? `<div class="absolute top-3 right-3 z-10">${badge}</div>` : ''}
                    <img src="${poster}" class="w-full h-72 object-cover group-hover:scale-105 transition duration-300">
                    <div class="p-4 flex-1 flex flex-col justify-between bg-slate-950/80">
                        <div>
                            <h4 class="font-bold text-sm text-white line-clamp-1 group-hover:text-sky-400 transition">${tit}</h4>
                            <p class="text-xs text-slate-400 mt-1">${ano} • ⭐ ${item.vote_average ? item.vote_average.toFixed(1) : 'N/A'}</p>
                        </div>
                        <button type="button" class="w-full bg-slate-800 hover:bg-sky-600 text-xs font-bold py-2.5 rounded-xl transition mt-3 border border-slate-700/60"><i class="fa-solid fa-list mr-1.5"></i>Ver Detalhes</button>
                    </div>
                </div>`;
            });
            elRes.innerHTML = html || '<p class="col-span-4 text-center text-slate-400 py-8">Nenhum resultado encontrado.</p>';
        }

        async function abrirDetalhes(tmdbId, tipo) {
            mudarAba('detail');
            document.getElementById('detail-header').innerHTML = '<div class="w-full text-center py-8 text-sky-400 font-bold"><i class="fa-solid fa-spinner fa-spin mr-2"></i>Carregando detalhes...</div>';
            document.getElementById('detail-tv-content').classList.add('hidden');
            document.getElementById('detail-movie-content').classList.add('hidden');

            const media = await fetch(`/api/details?tmdb_id=${tmdbId}&tipo=${tipo}`).then(r => r.json());
            currentDetailMedia = { tmdbId, tipo, info: media };

            const tit = media.title || media.name;
            const ano = (media.release_date || media.first_air_date || '0000').substring(0,4);
            const poster = media.poster_path ? `https://image.tmdb.org/t/p/w500${media.poster_path}` : 'https://via.placeholder.com/300x450?text=Sem+Capa';

            let statusBadge = '';
            if (tipo === 'tv') {
                statusBadge = renderBadgeSerie(media.estado_serie, media.novos_disponiveis || 0);
                if (media.total_lancados > 0) {
                    statusBadge += ` <span class="bg-slate-800 text-slate-300 border border-slate-700 px-3 py-1 rounded-full text-xs font-bold">${media.total_baixados || 0}/${media.total_lancados} ep(s)</span>`;
                }
            } else {
                if(media.status_local === 'COMPLETED') {
                    statusBadge = '<span class="bg-emerald-500/20 text-emerald-400 border border-emerald-500/40 px-3 py-1 rounded-full text-xs font-bold"><i class="fa-solid fa-circle-check mr-1"></i>Já no Jellyfin</span>';
                } else if(media.status_local) {
                    statusBadge = '<span class="bg-sky-500/20 text-sky-400 border border-sky-500/40 px-3 py-1 rounded-full text-xs font-bold"><i class="fa-solid fa-clock mr-1"></i>Em Fila</span>';
                }
            }

            document.getElementById('detail-header').innerHTML = `
                <img src="${poster}" class="w-44 rounded-2xl shadow-2xl object-cover self-center md:self-start">
                <div class="space-y-3 flex-1">
                    <div class="flex flex-wrap items-center gap-2">
                        <h2 class="text-2xl font-black text-white">${tit}</h2>
                        <span class="text-sm font-bold text-slate-400">(${ano})</span>${statusBadge}
                    </div>
                    <p class="text-xs text-amber-400 font-bold">⭐ ${media.vote_average ? media.vote_average.toFixed(1) : 'N/A'} / 10</p>
                    <p class="text-xs text-slate-300 leading-relaxed">${media.overview || 'Sem sinopse disponível.'}</p>
                </div>
            `;

            if(tipo === 'tv') {
                document.getElementById('detail-tv-content').classList.remove('hidden');
                carregarTemporadas(media.seasons || []);
            } else {
                document.getElementById('detail-movie-content').classList.remove('hidden');
                carregarFontesFilme(tmdbId);
            }
        }

        function carregarTemporadas(seasons) {
            let tabsHtml = '';
            const validSeasons = seasons.filter(s => s.season_number > 0);

            validSeasons.forEach((s, idx) => {
                const active = idx === 0 ? 'bg-sky-600 text-white' : 'bg-slate-800 text-slate-400 hover:bg-slate-700';
                tabsHtml += `<button type="button" onclick="selecionarTemporada(${s.season_number}, this)" class="season-btn ${active} px-4 py-2 rounded-xl font-bold text-xs whitespace-nowrap transition">Temporada ${s.season_number}</button>`;
            });

            document.getElementById('season-tabs').innerHTML = tabsHtml || '<p class="text-slate-400 text-xs">Nenhuma temporada encontrada.</p>';
            if(validSeasons.length > 0) {
                carregarEpisodios(validSeasons[0].season_number);
            }
        }

        async function selecionarTemporada(seasonNum, btn) {
            currentSelectedSeason = seasonNum;
            document.querySelectorAll('.season-btn').forEach(b => b.className = 'season-btn bg-slate-800 text-slate-400 hover:bg-slate-700 px-4 py-2 rounded-xl font-bold text-xs whitespace-nowrap transition');
            btn.className = 'season-btn bg-sky-600 text-white px-4 py-2 rounded-xl font-bold text-xs whitespace-nowrap transition';
            carregarEpisodios(seasonNum);
        }

        async function carregarEpisodios(seasonNum) {
            currentSelectedSeason = seasonNum;
            document.getElementById('episodes-grid').innerHTML = '<div class="col-span-2 text-center py-8 text-sky-400 font-bold"><i class="fa-solid fa-spinner fa-spin mr-2"></i>Carregando episódios...</div>';

            const episodes = await fetch(`/api/episodes?tmdb_id=${currentDetailMedia.tmdbId}&season=${seasonNum}`).then(r => r.json());

            let html = '';
            episodes.forEach(ep => {
                let statusTag = '<span class="text-xs bg-slate-800 text-slate-400 px-2.5 py-1 rounded-lg font-bold"><i class="fa-solid fa-download mr-1"></i>Baixar</span>';
                if(ep.status_local === 'COMPLETED') {
                    statusTag = '<span class="text-xs bg-emerald-500/20 text-emerald-400 border border-emerald-500/30 px-2.5 py-1 rounded-lg font-bold"><i class="fa-solid fa-check mr-1"></i>Já Baixado</span>';
                } else if(ep.status_local) {
                    statusTag = '<span class="text-xs bg-sky-500/20 text-sky-400 border border-sky-500/30 px-2.5 py-1 rounded-lg font-bold"><i class="fa-solid fa-clock mr-1"></i>Na Fila</span>';
                } else if(ep.lancado === true) {
                    statusTag = '<span class="text-xs bg-amber-400/20 text-amber-300 border border-amber-400/40 px-2.5 py-1 rounded-lg font-bold"><i class="fa-solid fa-sparkles mr-1"></i>Novo / Pendente</span>';
                }

                html += `
                <div class="glass p-4 rounded-2xl flex flex-col justify-between space-y-3 hover:border-sky-500/40 transition">
                    <div class="flex justify-between items-start gap-2">
                        <div>
                            <span class="text-xs font-black text-sky-400">EP ${ep.episode_number}</span>
                            <h4 class="font-bold text-white text-sm line-clamp-1">${ep.name}</h4>
                        </div>
                        ${statusTag}
                    </div>
                    <p class="text-xs text-slate-400 line-clamp-2">${ep.overview || 'Sem descrição.'}</p>
                    <button type="button" onclick="abrirModalFontesEp(${seasonNum}, ${ep.episode_number}, '${escaparJs(ep.name)}')" class="w-full bg-slate-800 hover:bg-sky-600 text-xs font-bold py-2 rounded-xl transition text-slate-200 border border-slate-700/60"><i class="fa-solid fa-magnifying-glass mr-1"></i>Opções de Download</button>
                </div>`;
            });

            document.getElementById('episodes-grid').innerHTML = html || '<p class="col-span-2 text-center text-slate-400">Nenhum episódio retornado.</p>';
        }

        async function baixarTemporadaCompleta() {
            if(!currentDetailMedia || currentDetailMedia.tipo !== 'tv') return;
            const seasonNum = currentSelectedSeason;
            const btn = document.getElementById('btn-download-season');

            const originalText = btn.innerHTML;
            btn.disabled = true;
            btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin mr-2"></i>Adicionando episódios à fila...';

            try {
                const res = await fetch('/api/queue/add_season', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({
                        tmdb_id: currentDetailMedia.tmdbId,
                        season: seasonNum
                    })
                }).then(r => r.json());

                if(res.success) {
                    showToast(res.message, 'success');
                    carregarEpisodios(seasonNum);
                } else {
                    showToast(`❌ Erro: ${res.message}`, 'error');
                }
            } catch(e) {
                showToast(`❌ Erro ao enviar solicitação: ${e}`, 'error');
            } finally {
                btn.disabled = false;
                btn.innerHTML = originalText;
            }
        }

        async function abrirModalFontesEp(season, ep, epName) {
            currentSelectedEp = { season, ep, epName };
            document.getElementById('ep-sources-modal').classList.remove('hidden');
            document.getElementById('ep-sources-title').innerText = `Opções para: S${String(season).padStart(2,'0')}E${String(ep).padStart(2,'0')} — ${epName}`;
            document.getElementById('ep-sources-list').innerHTML = '<div class="text-center py-6 text-sky-400 font-bold"><i class="fa-solid fa-spinner fa-spin mr-2"></i>Pesquisando fontes...</div>';

            const data = await fetch(`/api/sources?tmdb_id=${currentDetailMedia.tmdbId}&tipo=tv&season=${season}&episode=${ep}`).then(r => r.json());

            let html = '';
            (data.opcoes || []).forEach(opt => {
                let dubloTag = opt.qualidade.toUpperCase().includes('DUBLADO') ? '<span class="bg-emerald-500/20 text-emerald-400 border border-emerald-500/30 text-[10px] px-2 py-0.5 rounded-md font-bold ml-1">DUBLADO</span>' : '';
                html += `
                <div class="flex justify-between items-center bg-slate-900/90 p-3 rounded-2xl border border-slate-800 hover:border-sky-500/50">
                    <div>
                        <span class="text-xs font-black text-sky-400">[${opt.indexador}]</span>
                        <span class="text-xs font-bold text-white ml-2">${opt.qualidade}</span>${dubloTag}
                    </div>
                    <button type="button" onclick="adicionarEpAFila('${escaparJs(opt.url)}', '${escaparJs(opt.qualidade)}')" class="bg-emerald-600 hover:bg-emerald-500 text-xs font-bold px-4 py-2 rounded-xl transition shadow-lg shadow-emerald-600/20"><i class="fa-solid fa-plus mr-1"></i>Adicionar</button>
                </div>`;
            });

            document.getElementById('ep-sources-list').innerHTML = html || '<p class="text-xs text-amber-400 p-2 text-center">Nenhuma fonte automática encontrada. Cole um link direto abaixo.</p>';
        }

        function recarregarFontesEp() {
            if (currentSelectedEp) {
                abrirModalFontesEp(currentSelectedEp.season, currentSelectedEp.ep, currentSelectedEp.epName);
            }
        }

        function fecharModalEp() {
            document.getElementById('ep-sources-modal').classList.add('hidden');
        }

        async function adicionarEpAFila(url, qualidade) {
            const res = await fetch('/api/queue/add', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({
                    tipo: 'series',
                    tmdb_info: currentDetailMedia.info,
                    qualidade: qualidade,
                    url_fonte: url,
                    season: currentSelectedEp.season,
                    episode: currentSelectedEp.ep
                })
            }).then(r => r.json());

            showToast(res.message || 'Episódio adicionado à fila!', 'success');
            fecharModalEp();
            carregarEpisodios(currentSelectedSeason);
        }

        async function adicionarManualEp() {
            const url = document.getElementById('ep-manual-url').value.trim();
            if(!url) return showToast('Digite uma URL válida!', 'warning');
            adicionarEpAFila(url, 'LINK MANUAL 🔗');
        }

        async function carregarFontesFilme(tmdbId) {
            const container = document.getElementById('detail-movie-content');
            container.innerHTML = `
                <div class="flex justify-between items-center mb-4">
                    <h3 class="text-lg font-extrabold text-sky-400"><i class="fa-solid fa-cloud-arrow-down mr-2"></i>Opções de Download e Fontes</h3>
                    <button type="button" onclick="carregarFontesFilme('${tmdbId}')" class="bg-slate-800 hover:bg-sky-600 text-xs text-sky-400 hover:text-white font-bold px-3 py-2 rounded-xl border border-slate-700 transition flex items-center gap-1.5">
                        <i class="fa-solid fa-rotate-right"></i> Recarregar Fontes
                    </button>
                </div>
                <div id="movie-sources-list" class="space-y-3">
                    <div class="text-center py-6 text-sky-400 font-bold"><i class="fa-solid fa-spinner fa-spin mr-2"></i>Buscando fontes do filme...</div>
                </div>
            `;

            const data = await fetch(`/api/sources?tmdb_id=${tmdbId}&tipo=movie`).then(r => r.json());

            let html = '';
            (data.opcoes || []).forEach(opt => {
                let dubloTag = opt.qualidade.toUpperCase().includes('DUBLADO') ? '<span class="bg-emerald-500/20 text-emerald-400 border border-emerald-500/30 text-[10px] px-2 py-0.5 rounded-md font-bold ml-1">DUBLADO</span>' : '';
                html += `
                <div class="flex justify-between items-center bg-slate-900/90 p-4 rounded-2xl border border-slate-800 hover:border-sky-500/50">
                    <div>
                        <span class="text-xs font-black text-sky-400">[${opt.indexador}]</span>
                        <span class="text-sm font-bold text-white ml-2">${opt.qualidade}</span>${dubloTag}
                    </div>
                    <button type="button" onclick="adicionarFilmeAFila('${escaparJs(opt.url)}', '${escaparJs(opt.qualidade)}')" class="bg-emerald-600 hover:bg-emerald-500 text-xs font-bold px-5 py-2.5 rounded-xl transition shadow-lg shadow-emerald-600/20"><i class="fa-solid fa-plus mr-1"></i>Adicionar à Fila</button>
                </div>`;
            });

            document.getElementById('movie-sources-list').innerHTML = html || '<p class="text-xs text-amber-400 p-2 text-center">Nenhuma fonte encontrada nos indexadores. Clique em Recarregar para tentar novamente.</p>';
        }

        async function adicionarFilmeAFila(url, qualidade) {
            const res = await fetch('/api/queue/add', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({
                    tipo: 'movie',
                    tmdb_info: currentDetailMedia.info,
                    qualidade: qualidade,
                    url_fonte: url
                })
            }).then(r => r.json());

            showToast(res.message || 'Filme adicionado à fila!', 'success');
        }

        async function alternarPausaFila() {
            await fetch('/api/queue/toggle_pause', { method: 'POST' }).then(r => r.json());
            atualizarFilaEBiblioteca();
        }

        function filtrarBiblioteca(categoria) {
            filtroBibliotecaAtual = categoria;
            ['all', 'movie', 'series'].forEach(cat => {
                const btn = document.getElementById('lib-filter-' + cat);
                if (btn) {
                    btn.className = cat === categoria
                        ? 'px-4 py-2 rounded-xl transition bg-sky-600 text-white'
                        : 'px-4 py-2 rounded-xl transition text-slate-400 hover:text-white';
                }
            });
            atualizarFilaEBiblioteca();
        }

        function filtrarFila(categoria) {
            filtroFilaAtual = categoria;
            ['active', 'completed', 'failed', 'grouped'].forEach(cat => {
                const btn = document.getElementById('q-filter-' + cat);
                if (btn) {
                    btn.className = cat === categoria
                        ? 'px-4 py-2 rounded-xl transition bg-sky-600 text-white'
                        : 'px-4 py-2 rounded-xl transition text-slate-400 hover:text-white';
                }
            });
            atualizarFilaEBiblioteca();
        }

        function extrairGrupoTitulo(titulo) {
            const limpo = String(titulo || '').replace(/\s+S\d{1,2}E\d{1,3}.*$/i, '').trim();
            return limpo || 'Outros';
        }

        function renderPreviaPanel(filaCompleta, ultimaPrevia, ativosReais = null, emExecucaoId = null) {
            const panelEl = document.getElementById('preview-panel');
            if (!panelEl) return;

            const ativos = (filaCompleta || []).filter(i => i.status === 'PROCESSING');
            const totalAtivos = ativosReais !== null && ativosReais !== undefined ? ativosReais : ativos.length;
            let ativoHtml = '';
            if (ativos.length > 0) {
                const atual = ativos.find(i => emExecucaoId !== null && String(i.id) === String(emExecucaoId)) || ativos[0];
                const prog = (atual.progresso_texto || 'Processando...').replace(/\\n/g, '<br>').replace(/`/g, '');
                ativoHtml = `
                <div class="glass p-4 rounded-2xl border border-sky-500/40 space-y-2">
                    <div class="flex items-center justify-between">
                        <span class="text-xs font-black uppercase tracking-wider text-sky-400"><i class="fa-solid fa-satellite-dish mr-1.5 animate-pulse"></i>Baixando Agora</span>
                        <span class="text-xs font-bold text-slate-400">${totalAtivos} ativo(s)</span>
                    </div>
                    <p class="font-extrabold text-white text-sm">${atual.titulo}</p>
                    <p class="text-xs text-slate-300 font-mono bg-slate-950/80 p-2.5 rounded-xl border border-slate-800">${prog}</p>
                </div>`;
            } else {
                const pendentesQtd = (filaCompleta || []).filter(i => i.status === 'PENDING').length;
                ativoHtml = `
                <div class="glass p-4 rounded-2xl border border-slate-800 space-y-2">
                    <div class="flex items-center justify-between">
                        <span class="text-xs font-black uppercase tracking-wider text-slate-400"><i class="fa-solid fa-hourglass-half mr-1.5"></i>Estado do Processamento</span>
                        <span class="text-xs font-bold text-sky-400">${pendentesQtd} pendente(s)</span>
                    </div>
                    <p class="font-bold text-slate-200 text-sm">${pendentesQtd > 0 ? 'Aguardando próximo item da fila...' : 'Nenhum download em execução no momento.'}</p>
                    <p class="text-xs text-slate-400">Assim que um item iniciar, o progresso aparece aqui em tempo real.</p>
                </div>`;
            }

            let addHtml = '';
            if (ultimaPrevia && ultimaPrevia.quantidade > 0) {
                const listaChip = (ultimaPrevia.itens || []).slice(0, 5).map(it =>
                    `<span class="inline-block bg-slate-900 border border-slate-700 text-slate-200 text-[11px] font-bold px-2.5 py-1 rounded-lg">${it.titulo}</span>`
                ).join(' ');
                addHtml = `
                <div class="glass p-4 rounded-2xl border border-emerald-500/30 space-y-2">
                    <div class="flex items-center justify-between">
                        <span class="text-xs font-black uppercase tracking-wider text-emerald-400"><i class="fa-solid fa-eye mr-1.5"></i>Prévia Recente</span>
                        <span class="text-xs font-bold text-emerald-300">${ultimaPrevia.quantidade} item(ns)</span>
                    </div>
                    <p class="font-bold text-white text-sm">${ultimaPrevia.resumo}</p>
                    <div class="flex flex-wrap gap-1.5 pt-1">${listaChip}</div>
                </div>`;
            }

            panelEl.innerHTML = ativoHtml + addHtml;
        }

        function renderCardFila(item) {
            let badgeItem = 'bg-slate-800 text-slate-300';
            let ico = 'fa-clock';
            if(item.status === 'PROCESSING') { badgeItem = 'bg-blue-600/30 border border-blue-500/50 text-blue-400 animate-pulse'; ico = 'fa-spinner fa-spin'; }
            if(item.status === 'COMPLETED') { badgeItem = 'bg-emerald-500/20 border border-emerald-500/40 text-emerald-400'; ico = 'fa-circle-check'; }
            if(item.status === 'FAILED') { badgeItem = 'bg-rose-500/20 border border-rose-500/40 text-rose-400'; ico = 'fa-triangle-exclamation'; }

            let progText = (item.progresso_texto || '').replace(/\\n/g, '<br>').replace(/`/g, '');

            return `
            <div class="glass p-5 rounded-2xl flex flex-col justify-between gap-3 border border-slate-700/50">
                <div class="flex justify-between items-start gap-2">
                    <div>
                        <div class="flex flex-wrap items-center gap-2">
                            <span class="font-extrabold text-white text-base">${item.titulo}</span>
                            <span class="text-xs px-3 py-1 rounded-full ${badgeItem} font-bold flex items-center gap-1"><i class="fa-solid ${ico}"></i>${item.status}</span>
                        </div>
                        <p class="text-xs text-sky-400 font-bold mt-1">${item.qualidade}</p>
                    </div>
                    <div class="flex flex-wrap gap-2">
                        ${item.status === 'FAILED' ? `<button type="button" onclick="retryFila('${item.id}')" class="bg-amber-600 hover:bg-amber-500 text-xs font-bold px-3 py-1.5 rounded-xl transition shadow-md shadow-amber-600/20"><i class="fa-solid fa-rotate-right mr-1"></i>Tentar Novamente</button>` : ''}
                        <button type="button" onclick="deletarFila('${item.id}')" class="bg-slate-800 hover:bg-rose-900 text-xs text-slate-400 hover:text-rose-200 px-3 py-1.5 rounded-xl border border-slate-700/60 transition"><i class="fa-solid fa-trash"></i></button>
                    </div>
                </div>
                <div class="bg-slate-950/80 p-3 rounded-xl border border-slate-800/80">
                    <p class="text-xs text-slate-300 font-mono leading-relaxed">${progText}</p>
                </div>
                ${item.erro_msg ? `<p class="text-xs text-rose-400 bg-rose-950/60 p-3 rounded-xl border border-rose-900/50">${item.erro_msg}</p>` : ''}
            </div>`;
        }

        async function atualizarFilaEBiblioteca() {
            const data = await fetch('/api/queue').then(r => r.json());
            processarNotificacoesFila(data);
            isQueuePaused = data.fila_pausada;

            const badge = document.getElementById('queue-status-badge');
            const btnPause = document.getElementById('btn-toggle-pause');

            if(isQueuePaused && badge && btnPause) {
                badge.className = 'text-xs px-3 py-1 rounded-full font-bold bg-amber-500/20 text-amber-400 border border-amber-500/30';
                badge.innerHTML = '<i class="fa-solid fa-pause mr-1"></i>FILA PAUSADA';
                btnPause.className = 'px-5 py-2.5 rounded-xl font-extrabold text-xs transition flex items-center gap-2 shadow-lg bg-emerald-600 hover:bg-emerald-500 text-white shadow-emerald-600/30';
                btnPause.innerHTML = '<i class="fa-solid fa-play"></i> Iniciar Fila';
            } else if(badge && btnPause) {
                badge.className = 'text-xs px-3 py-1 rounded-full font-bold bg-emerald-500/20 text-emerald-400 border border-emerald-500/30';
                badge.innerHTML = '<i class="fa-solid fa-play mr-1"></i>FILA ATIVA';
                btnPause.className = 'px-5 py-2.5 rounded-xl font-extrabold text-xs transition flex items-center gap-2 shadow-lg bg-amber-600 hover:bg-amber-500 text-white shadow-amber-600/30';
                btnPause.innerHTML = '<i class="fa-solid fa-pause"></i> Pausar Fila';
            }

            const filaTotal = data.fila || [];
            renderPreviaPanel(filaTotal, data.ultima_previa, data.ativos_reais, data.em_execucao_id);

            let qHtml = '';
            const queueListEl = document.getElementById('queue-list');

            if (filtroFilaAtual === 'grouped') {
                const grupos = {};
                filaTotal.slice(0, 60).forEach(item => {
                    const chave = extrairGrupoTitulo(item.titulo);
                    if (!grupos[chave]) grupos[chave] = [];
                    grupos[chave].push(item);
                });
                const nomesGrupos = Object.keys(grupos).slice(0, 12);
                nomesGrupos.forEach(grupo => {
                    const itensGrupo = grupos[grupo];
                    qHtml += `
                    <div class="glass p-4 rounded-2xl border border-slate-700/60 space-y-3">
                        <div class="flex items-center justify-between border-b border-slate-800 pb-2">
                            <h3 class="font-extrabold text-sky-400 text-sm"><i class="fa-solid fa-folder-open mr-2"></i>${grupo}</h3>
                            <span class="text-xs font-bold text-slate-400">${itensGrupo.length} item(ns)</span>
                        </div>
                        <div class="space-y-2.5">
                            ${itensGrupo.slice(0, 6).map(renderCardFila).join('')}
                        </div>
                    </div>`;
                });
                if (queueListEl) {
                    queueListEl.innerHTML = qHtml || '<p class="text-slate-400 text-sm py-8 text-center font-semibold">Nenhum item agrupado na fila.</p>';
                }
            } else {
                let filaFiltrada = filaTotal;
                if (filtroFilaAtual === 'active') {
                    filaFiltrada = filaFiltrada.filter(item => item.status === 'PENDING' || item.status === 'PROCESSING');
                } else if (filtroFilaAtual === 'failed') {
                    filaFiltrada = filaFiltrada.filter(item => item.status === 'FAILED');
                } else if (filtroFilaAtual === 'completed') {
                    filaFiltrada = filaFiltrada.filter(item => item.status === 'COMPLETED');
                }

                const itensExibicao = filaFiltrada.slice(0, LIMITE_FILA_TELA);
                qHtml = itensExibicao.map(renderCardFila).join('');

                if(queueListEl) {
                    if (itensExibicao.length === 0) {
                        let msgVazio = 'Nenhum item pendente na fila.';
                        if (filtroFilaAtual === 'failed') msgVazio = '🎉 Nenhuma falha registrada!';
                        if (filtroFilaAtual === 'completed') msgVazio = 'Nenhum item concluído na visualização recente.';
                        queueListEl.innerHTML = `<p class="text-slate-400 text-sm py-8 text-center font-semibold">${msgVazio}</p>`;
                    } else {
                        queueListEl.innerHTML = qHtml;
                    }
                }
            }

            let salvos = data.salvos || [];
            if (filtroBibliotecaAtual !== 'all') {
                salvos = salvos.filter(m => m.tipo === filtroBibliotecaAtual);
            }
            salvos = salvos.slice(0, LIMITE_BIBLIOTECA_TELA);

            let lHtml = '';
            salvos.forEach(m => {
                let icone = 'fa-film text-sky-400';
                let tagTipo = 'FILME';
                if (m.tipo === 'series') { icone = 'fa-tv text-indigo-400'; tagTipo = 'SÉRIE'; }

                lHtml += `
                <div class="glass p-4 rounded-2xl flex justify-between items-center border border-slate-800 hover:border-slate-700 transition gap-2">
                    <div class="flex items-center gap-3.5 min-w-0">
                        <div class="w-10 h-10 rounded-xl bg-slate-900 border border-slate-700/60 flex items-center justify-center text-lg shrink-0">
                            <i class="fa-solid ${icone}"></i>
                        </div>
                        <div class="min-w-0">
                            <span class="text-[10px] font-black tracking-wider text-slate-400">${tagTipo}</span>
                            <h4 class="font-bold text-white text-sm truncate">${m.titulo} ${m.ano && m.ano !== 'N/A' && m.ano !== '0000' ? `(${m.ano})` : ''}</h4>
                            <p class="text-xs text-sky-400 font-semibold mt-0.5 truncate">${m.qualidade || 'Ativo'}</p>
                        </div>
                    </div>
                    <button type="button" onclick="deletarMidia('${escaparJs(m.media_id)}')" title="Apagar da biblioteca" class="text-slate-500 hover:text-rose-400 p-2.5 transition text-base rounded-xl hover:bg-rose-950/30 shrink-0">
                        <i class="fa-solid fa-trash"></i>
                    </button>
                </div>`;
            });

            const libraryListEl = document.getElementById('library-list');
            if(libraryListEl) libraryListEl.innerHTML = lHtml || `<p class="text-slate-400 text-sm py-8 col-span-full text-center">Nenhuma mídia encontrada na categoria selecionada.</p>`;
        }

        async function retryFila(id) {
            await fetch('/api/queue/retry', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({id}) });
            showToast('Item reenviado para a fila!', 'success');
            atualizarFilaEBiblioteca();
        }

        async function deletarFila(id) {
            await fetch('/api/queue/delete', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({id}) });
            atualizarFilaEBiblioteca();
        }

        async function deletarMidia(media_id) {
            if(!confirm('Tem certeza que deseja apagar esta mídia do Jellyfin?')) return;
            await fetch('/api/queue/delete', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({media_id}) });
            atualizarFilaEBiblioteca();
        }

        document.addEventListener('DOMContentLoaded', () => {
            carregarDashboardHome();
            carregarFrostStream();
            monitorarNotificacoesFila();
        });

        document.addEventListener('visibilitychange', () => {
            if (!document.hidden) {
                const secQueue = document.getElementById('sec-queue');
                const secLib = document.getElementById('sec-library');
                if ((secQueue && !secQueue.classList.contains('hidden')) || (secLib && !secLib.classList.contains('hidden'))) {
                    atualizarFilaEBiblioteca();
                } else {
                    monitorarNotificacoesFila();
                }
            }
        });

        setInterval(() => {
            if (document.hidden) return;
            const secQueue = document.getElementById('sec-queue');
            const secLib = document.getElementById('sec-library');
            if ((secQueue && !secQueue.classList.contains('hidden')) || (secLib && !secLib.classList.contains('hidden'))) {
                atualizarFilaEBiblioteca();
            } else {
                monitorarNotificacoesFila();
            }
        }, 5000);
    </script>
</body>
</html>
"""
    return web.Response(text=html, content_type="text/html")


# ==============================================================================
# 8. INICIALIZAÇÃO DO SERVIDOR HTTP
# ==============================================================================
class _FiltroAccessLogPolling(logging.Filter):
    """Reduz ruído de polling 200 OK em /api/queue e /api/collector/seasons/status."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if ('"GET /api/queue ' in msg or '"GET /api/collector/seasons/status ' in msg) and ' 200 ' in msg:
            return False
        return True


async def iniciar_servidor():
    global _WORKER_TASK
    init_db()
    recuperar_fila_travada_startup()
    access_logger = logging.getLogger("aiohttp.access")
    if not any(isinstance(f, _FiltroAccessLogPolling) for f in access_logger.filters):
        access_logger.addFilter(_FiltroAccessLogPolling())
    if Config.TELEGRAM_TOKEN:
        await client.start(bot_token=Config.TELEGRAM_TOKEN)
        logger.info("🤖 Sessão do Telethon iniciada no servidor HTTP.")
    else:
        logger.warning("⚠️ TELEGRAM_TOKEN não configurado; iniciando servidor HTTP sem autenticação de bot.")

    if _WORKER_TASK is None or _WORKER_TASK.done():
        _WORKER_TASK = asyncio.create_task(worker_fila_processamento())

    app = web.Application()

    app.router.add_route("*", "/stream/{media_id}", handle_stream)
    app.router.add_get("/web", handle_web_app)

    app.router.add_get("/api/addon/froststream", api_get_froststream)
    app.router.add_post("/api/addon/froststream", api_set_froststream)
    app.router.add_post("/api/collector/seasons", api_collector_seasons)
    app.router.add_get("/api/collector/seasons/status", api_collector_seasons_status)

    app.router.add_get("/api/search", api_search)
    app.router.add_get("/api/details", api_details)
    app.router.add_get("/api/episodes", api_episodes)
    app.router.add_get("/api/sources", api_sources)
    app.router.add_post("/api/queue/add", api_add_queue)
    app.router.add_post("/api/nextcloud/add", api_nextcloud_add)
    app.router.add_post("/api/season/import-batch", api_season_import_batch)
    app.router.add_post("/api/queue/add_season", api_add_season_queue)
    app.router.add_post("/api/queue/toggle_pause", api_toggle_queue_pause)
    app.router.add_get("/api/queue", api_get_queue)
    app.router.add_post("/api/queue/retry", api_retry_queue)
    app.router.add_post("/api/queue/delete", api_delete_queue)
    app.router.add_post("/api/import-links", api_import_links)

    app.router.add_get("/api/catalog/movies", api_catalog_movies)
    app.router.add_get("/api/catalog/series", api_catalog_series)
    app.router.add_get("/api/series/continue", api_series_continue)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", Config.PORTA_STREAM_LOCAL)
    await site.start()
    logger.info(f"🌐 Servidor de Streaming rodando na porta {Config.PORTA_STREAM_LOCAL}")
    logger.info(f"🌐 Painel Web do JellyBot disponível em http://{Config.IP_SERVIDOR}:{Config.PORTA_STREAM_LOCAL}/web")


if __name__ == "__main__":
    async def _main():
        await iniciar_servidor()
        await asyncio.Event().wait()

    asyncio.run(_main())
