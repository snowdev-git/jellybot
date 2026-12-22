import json
import os
import re
import time
import urllib.parse
import urllib.request

ARQUIVO_SAIDA = "links_stremio.json"
ENV_FILE = ".env"
INDEXADORES_FILE = "indexadores_coletor.json"

TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "3755e8749d79c3d9b395e2041c281a52").strip()

FROSTSTREAM_PADRAO = "https://froststream.cloutteam.com/usr_a48cee213ab294d6aa0f/manifest.json"
FENIXFLIX_PADRAO = os.environ.get("FENIXFLIX_ADDON_URL", "").strip()
CONFIGURE_URL_PADRAO = "https://froststream.cloutteam.com/configure"

VPS_IMPORT_URL = os.environ.get(
    "VPS_IMPORT_URL",
    "http://147.15.81.69:8081/api/import-links"
).strip()

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json,text/plain,*/*"
}


def normalizar_url_addon(url_raw: str) -> str:
    u = str(url_raw or "").strip()
    if not u:
        return ""
    if u.startswith("stremio://"):
        u = "https://" + u[len("stremio://"):]
    if u.endswith("/manifest.json"):
        u = u[:-len("/manifest.json")]
    if u.endswith("/configure"):
        u = u[:-len("/configure")]
    return u.rstrip("/")


def carregar_indexadores_salvos() -> list:
    padrao = [
        {"nome": "FrostStream", "url": normalizar_url_addon(os.environ.get("ADDON_BASE_URL") or FROSTSTREAM_PADRAO)},
        {"nome": "FenixFlix", "url": normalizar_url_addon(FENIXFLIX_PADRAO)},
    ]
    if os.path.exists(INDEXADORES_FILE):
        try:
            with open(INDEXADORES_FILE, "r", encoding="utf-8") as f:
                dados = json.load(f)
                if isinstance(dados, list) and dados:
                    mapa = {item["nome"].lower(): normalizar_url_addon(item.get("url", "")) for item in padrao}
                    for item in dados:
                        if isinstance(item, dict) and item.get("nome"):
                            nome = str(item["nome"]).strip()
                            url = normalizar_url_addon(item.get("url", ""))
                            mapa[nome.lower()] = url
                            if nome.lower() not in ("froststream", "fenixflix"):
                                padrao.append({"nome": nome, "url": url})
                    for p in padrao:
                        if p["nome"].lower() in mapa:
                            p["url"] = mapa[p["nome"].lower()]
        except Exception:
            pass
    return padrao


def salvar_indexadores(indexadores: list):
    try:
        with open(INDEXADORES_FILE, "w", encoding="utf-8") as f:
            json.dump(indexadores, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

    frost = next((normalizar_url_addon(i.get("url", "")) for i in indexadores if str(i.get("nome", "")).lower() == "froststream"), "")
    fenix = next((normalizar_url_addon(i.get("url", "")) for i in indexadores if str(i.get("nome", "")).lower() == "fenixflix"), "")
    if frost:
        os.environ["ADDON_BASE_URL"] = frost
    if fenix:
        os.environ["FENIXFLIX_ADDON_URL"] = fenix

    linhas = []
    if os.path.exists(ENV_FILE):
        try:
            with open(ENV_FILE, "r", encoding="utf-8") as f:
                linhas = f.readlines()
        except Exception:
            linhas = []

    pares = {}
    if frost:
        pares["ADDON_BASE_URL"] = frost
    pares["FENIXFLIX_ADDON_URL"] = fenix

    novas_linhas = []
    chaves_vistas = set()
    for linha in linhas:
        chave = linha.split("=", 1)[0].strip() if "=" in linha else ""
        if chave in pares:
            novas_linhas.append(f"{chave}={pares[chave]}\n")
            chaves_vistas.add(chave)
        else:
            novas_linhas.append(linha)

    for chave, val in pares.items():
        if chave not in chaves_vistas:
            if novas_linhas and not novas_linhas[-1].endswith("\n"):
                novas_linhas[-1] += "\n"
            novas_linhas.append(f"{chave}={val}\n")

    try:
        with open(ENV_FILE, "w", encoding="utf-8") as f:
            f.writelines(novas_linhas)
    except Exception:
        pass


def configurar_indexadores() -> list:
    indexadores = carregar_indexadores_salvos()
    print(f"\n🔗 Painel FrostStream: {CONFIGURE_URL_PADRAO}")

    for idx in indexadores:
        nome = idx["nome"]
        atual = idx.get("url", "")
        exibicao = f"{atual}/manifest.json" if atual else "(não configurado)"
        print(f"• {nome}: {exibicao}")
        digitado = input(f"  Novo link do {nome} (ou Enter para manter): ").strip()
        if digitado:
            idx["url"] = normalizar_url_addon(digitado)
            print(f"  ✅ {nome} atualizado -> {idx['url']}")

    ativos = [i for i in indexadores if i.get("url")]
    salvar_indexadores(indexadores)
    print(f"📡 Indexadores ativos ({len(ativos)}): " + (", ".join(i["nome"] for i in ativos) if ativos else "nenhum"))
    return ativos


class LeitorClipboard:
    def __init__(self):
        self._root = None
        try:
            import tkinter as tk
            self._root = tk.Tk()
            self._root.withdraw()
        except Exception:
            self._root = None

    def ler(self) -> str:
        if not self._root:
            return ""
        try:
            self._root.update_idletasks()
            texto = self._root.clipboard_get()
            return str(texto).strip() if texto else ""
        except Exception:
            return ""

    def fechar(self):
        if self._root:
            try:
                self._root.destroy()
            except Exception:
                pass
            self._root = None


def carregar_json_existente():
    if os.path.exists(ARQUIVO_SAIDA):
        try:
            with open(ARQUIVO_SAIDA, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("itens"), list):
                    return data
        except Exception:
            pass
    return {"itens": []}


def salvar_json(dados):
    with open(ARQUIVO_SAIDA, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2)


def http_get_json(url: str, timeout: int = 12):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def http_post_json(url: str, payload: dict, timeout: int = 20):
    corpo = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=corpo,
        headers={**HEADERS, "Content-Type": "application/json; charset=utf-8"},
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def e_dublado(texto: str) -> bool:
    t = str(texto or "").upper()
    if (
        "LEGENDADO" in t
        and "DUBLADO" not in t
        and "PORTUGU" not in t
        and "PT-BR" not in t
        and "PT/BR" not in t
    ):
        return False

    padroes_pt = [
        r"\bDUBLADO\b",
        r"\bDUB\b",
        r"\bPORTUGU[EÊ]S\b",
        r"\bPT-BR\b",
        r"\bPT/BR\b",
        r"\bPTBR\b",
        r"🇧🇷\s*DUBLADO",
        r"🌐\s*PORTUGU",
    ]
    return any(re.search(p, t) for p in padroes_pt)


def _pontuacao_qualidade(rotulo: str, nome_idx: str = "") -> int:
    u = str(rotulo or "").upper()
    score = 0
    if "fenix" in str(nome_idx or "").lower():
        score += 10
    if "DUBLADO" in u or "🇧🇷" in u:
        score += 20
    if "PORTUGU" in u or "PT-BR" in u or "PT/BR" in u:
        score += 15
    if "1080P" in u or "FHD" in u:
        score += 10
    elif "720P" in u or "HD" in u:
        score += 5
    return score


def formatar_rotulo_stream(s: dict, nome_idx: str = "") -> str:
    partes = []
    for chave in ("name", "title", "description", "behaviorHints"):
        val = s.get(chave)
        if isinstance(val, dict):
            fname = val.get("filename")
            if fname:
                partes.append(str(fname).strip())
        elif val:
            partes.append(str(val).strip())

    unicas = []
    for p in partes:
        if p and p not in unicas:
            unicas.append(p)
    base = " | ".join(unicas) if unicas else "1080p FHD (DUBLADO 🇧🇷)"
    return f"[{nome_idx}] {base}" if nome_idx else base


def escolher_melhor_stream(streams: list, apenas_pt: bool = True, nome_idx: str = ""):
    if not isinstance(streams, list) or not streams:
        return None

    candidatos_pt = []
    outros = []

    for s in streams:
        if not isinstance(s, dict):
            continue
        url = str(s.get("url") or "").strip()
        if not url.startswith("http"):
            continue
        rotulo = formatar_rotulo_stream(s, nome_idx=nome_idx)
        item = {"url": url, "rotulo": rotulo, "indexador": nome_idx}
        if e_dublado(rotulo):
            candidatos_pt.append(item)
        else:
            outros.append(item)

    if candidatos_pt:
        candidatos_pt.sort(key=lambda x: _pontuacao_qualidade(x["rotulo"], nome_idx), reverse=True)
        return candidatos_pt[0]

    if not apenas_pt and outros:
        outros.sort(key=lambda x: _pontuacao_qualidade(x["rotulo"], nome_idx), reverse=True)
        return outros[0]

    return None


def buscar_filme_tmdb(query: str):
    if not TMDB_API_KEY or not query:
        return []
    url = (
        f"https://api.themoviedb.org/3/search/movie"
        f"?api_key={urllib.parse.quote(TMDB_API_KEY)}"
        f"&query={urllib.parse.quote(query)}&language=pt-BR"
    )
    try:
        payload = http_get_json(url)
        return (payload.get("results") or [])[:5]
    except Exception:
        return []


def obter_detalhes_filme_tmdb(tmdb_id: str):
    if not TMDB_API_KEY or not tmdb_id:
        return None
    url = (
        f"https://api.themoviedb.org/3/movie/{urllib.parse.quote(str(tmdb_id))}"
        f"?api_key={urllib.parse.quote(TMDB_API_KEY)}&language=pt-BR&append_to_response=external_ids"
    )
    try:
        return http_get_json(url)
    except Exception:
        return None


def extrair_meta_filme(det: dict, fallback_titulo: str = "", fallback_ano: str = "0000"):
    if not isinstance(det, dict):
        titulo_limpo = re.sub(r'[\\/*?:"<>|]', "", fallback_titulo).strip() or "Filme"
        ano_limpo = fallback_ano[:4] if fallback_ano and fallback_ano != "0000" else "0000"
        return titulo_limpo, ano_limpo, ""

    nome_raw = str(det.get("title") or det.get("original_title") or fallback_titulo).strip()
    titulo_limpo = re.sub(r'[\\/*?:"<>|]', "", nome_raw).strip() or "Filme"

    data_lanc = str(det.get("release_date") or "").strip()
    ano_limpo = data_lanc[:4] if len(data_lanc) >= 4 else (fallback_ano[:4] if fallback_ano else "0000")

    ext = det.get("external_ids") if isinstance(det.get("external_ids"), dict) else {}
    imdb_id = str(ext.get("imdb_id") or det.get("imdb_id") or "").strip()

    return titulo_limpo, ano_limpo, imdb_id


def buscar_streams_filme_em_indexadores(indexadores: list, imdb_id: str, apenas_pt: bool):
    if not imdb_id or not indexadores:
        return None

    candidatos = []
    for idx in indexadores:
        nome = idx.get("nome") or "Addon"
        base = normalizar_url_addon(idx.get("url", ""))
        if not base:
            continue
        url = f"{base}/stream/movie/{urllib.parse.quote(imdb_id)}.json"
        try:
            data = http_get_json(url)
            if isinstance(data, dict) and data.get("error"):
                print(f"⚠️ {nome} retornou erro: {data.get('error')}")
                continue
            streams = data.get("streams", []) if isinstance(data, dict) else []
            escolhido = escolher_melhor_stream(streams, apenas_pt=apenas_pt, nome_idx=nome)
            if escolhido:
                candidatos.append(escolhido)
        except Exception as e:
            print(f"⚠️ {nome} indisponível ou sem retorno ({e}).")

    if not candidatos:
        return None

    candidatos.sort(key=lambda x: _pontuacao_qualidade(x["rotulo"], x.get("indexador", "")), reverse=True)
    return candidatos[0]


def escolher_filme():
    entrada = input("\nNome do filme OU TMDB ID (ou 'sair'): ").strip()
    if not entrada or entrada.lower() in ("sair", "exit", "q"):
        return None

    if entrada.isdigit():
        det = obter_detalhes_filme_tmdb(entrada)
        titulo, ano, imdb_id = extrair_meta_filme(det, fallback_titulo=f"Filme {entrada}")
        print(f"🎬 Selecionado: {titulo} ({ano}) [TMDB: {entrada} | IMDb: {imdb_id or 'N/A'}]")
        return str(entrada), titulo, ano, imdb_id

    resultados = buscar_filme_tmdb(entrada)
    if resultados:
        print("Resultados no TMDB:")
        for idx, item in enumerate(resultados, start=1):
            nome = item.get("title") or "Sem título"
            ano_item = str(item.get("release_date") or "0000")[:4]
            print(f"  [{idx}] {nome} ({ano_item}) — ID: {item.get('id')}")
        print("  [0] Digitar ID manualmente")

        escolha = input("Escolha o número [1]: ").strip() or "1"
        if escolha.isdigit() and 1 <= int(escolha) <= len(resultados):
            sel = resultados[int(escolha) - 1]
            tmdb_id = str(sel.get("id"))
            det = obter_detalhes_filme_tmdb(tmdb_id)
            titulo, ano, imdb_id = extrair_meta_filme(
                det or sel,
                fallback_titulo=str(sel.get("title") or entrada),
                fallback_ano=str(sel.get("release_date") or "0000")
            )
            print(f"🎬 Selecionado: {titulo} ({ano}) [TMDB: {tmdb_id} | IMDb: {imdb_id or 'N/A'}]")
            return tmdb_id, titulo, ano, imdb_id

    tmdb_id = input("Digite o TMDB ID do filme: ").strip()
    if not tmdb_id:
        return None
    det = obter_detalhes_filme_tmdb(tmdb_id)
    titulo, ano, imdb_id = extrair_meta_filme(det, fallback_titulo=entrada)
    if ano == "0000":
        ano_dig = input("Ano (ex: 2024) [0000]: ").strip()[:4]
        if ano_dig:
            ano = ano_dig
    if not imdb_id:
        imdb_id = input("IMDb ID (opcional, ex: tt1234567): ").strip()
    return str(tmdb_id), titulo, ano, imdb_id


def aguardar_link_novo(clip_reader: LeitorClipboard, ultimo_clip: str, urls_salvas: set):
    print("📋 Copie o link dublado do filme no Stremio (Ctrl+C no link)...")
    while True:
        clip = clip_reader.ler()
        if clip and clip != ultimo_clip and clip.startswith("http"):
            ultimo_clip = clip
            if clip in urls_salvas:
                print("⚠️ Link já está no JSON, copie outro ou aguarde...")
                time.sleep(0.4)
                continue
            return clip, ultimo_clip
        time.sleep(0.4)


def resolver_qualidade_e_url(indexadores: list, imdb_id: str, clip_reader: LeitorClipboard, ultimo_clip: str, urls_salvas: set, apenas_pt: bool):
    stream_addon = buscar_streams_filme_em_indexadores(indexadores, imdb_id, apenas_pt=apenas_pt)
    if stream_addon:
        print(f"🔎 Fonte encontrada: {stream_addon['rotulo']}")

    modo = input("Usar (1) Link do Clipboard do Stremio ou (2) Link direto do Addon? [1]: ").strip() or "1"
    if modo == "2" and stream_addon:
        return stream_addon["url"], stream_addon["rotulo"], ultimo_clip

    url_link, ultimo_clip = aguardar_link_novo(clip_reader, ultimo_clip, urls_salvas)
    qualidade = stream_addon["rotulo"] if stream_addon else "1080p FHD (DUBLADO 🇧🇷)"
    return url_link, qualidade, ultimo_clip


def enviar_para_vps(dados: dict):
    if not VPS_IMPORT_URL or not dados.get("itens"):
        return
    resp = input(f"Enviar {len(dados['itens'])} item(ns) para a VPS ({VPS_IMPORT_URL})? (s/N): ").strip().lower()
    if resp != "s":
        return
    try:
        res = http_post_json(VPS_IMPORT_URL, dados)
        print(f"🚀 Resposta da VPS: {res}")
    except Exception as e:
        print(f"❌ Falha ao enviar para a VPS: {e}")


def main():
    print("=== COLETOR COMPLETO DE FILMES -> JELLYBOT ===")
    indexadores = configurar_indexadores()
    apenas_pt = (input("Priorizar/exigir Dublado ou Português no addon? (s/n) [s]: ").strip().lower() or "s") == "s"

    dados = carregar_json_existente()
    urls_salvas = {item.get("url") for item in dados["itens"] if item.get("url")}
    ids_salvos = {
        f"movie_{item.get('tmdb_id')}"
        for item in dados["itens"]
        if item.get("tipo") == "movie" and item.get("tmdb_id")
    }

    clip_reader = LeitorClipboard()
    ultimo_clip = clip_reader.ler()

    try:
        while True:
            escolhido = escolher_filme()
            if not escolhido:
                break

            tmdb_id, titulo, ano, imdb_id = escolhido
            chave_filme = f"movie_{tmdb_id}"
            if chave_filme in ids_salvos:
                resp = input(f"⚠️ '{titulo}' já consta em {ARQUIVO_SAIDA}. Adicionar mesmo assim? (s/N): ").strip().lower()
                if resp != "s":
                    continue

            url_link, qualidade, ultimo_clip = resolver_qualidade_e_url(
                indexadores=indexadores,
                imdb_id=imdb_id,
                clip_reader=clip_reader,
                ultimo_clip=ultimo_clip,
                urls_salvas=urls_salvas,
                apenas_pt=apenas_pt
            )

            item = {
                "tipo": "movie",
                "tmdb_id": str(tmdb_id),
                "imdb_id": imdb_id,
                "titulo": titulo,
                "ano": ano,
                "qualidade": qualidade,
                "url": url_link
            }
            dados["itens"].append(item)
            urls_salvas.add(url_link)
            ids_salvos.add(chave_filme)
            salvar_json(dados)
            print(f"✅ Salvo [{len(dados['itens'])}]: {titulo} ({ano}) | {qualidade[:45]}")

    except KeyboardInterrupt:
        print("\nInterrompido pelo usuário.")
    finally:
        clip_reader.fechar()
        print(f"Arquivo '{ARQUIVO_SAIDA}' pronto com {len(dados['itens'])} item(ns).")
        enviar_para_vps(dados)


if __name__ == "__main__":
    main()