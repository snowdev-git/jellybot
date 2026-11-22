import json
import os
import re
import time
import urllib.parse
import urllib.request

ARQUIVO_SAIDA = "links_stremio.json"
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "3755e8749d79c3d9b395e2041c281a52").strip()
ADDON_BASE_URL = os.environ.get(
    "ADDON_BASE_URL",
    "https://froststream.cloutteam.com/usr_a48cee213ab294d6aa0f"
).rstrip("/")
VPS_IMPORT_URL = os.environ.get(
    "VPS_IMPORT_URL",
    "http://147.15.81.69:8081/api/import-links"
).strip()

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json,text/plain,*/*"
}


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


def _pontuacao_qualidade(rotulo: str) -> int:
    u = str(rotulo or "").upper()
    score = 0
    if "DUBLADO" in u or "🇧🇷" in u:
        score += 20
    if "PORTUGU" in u or "PT-BR" in u or "PT/BR" in u:
        score += 15
    if "1080P" in u or "FHD" in u:
        score += 10
    elif "720P" in u or "HD" in u:
        score += 5
    return score


def formatar_rotulo_stream(s: dict) -> str:
    partes = []
    for chave in ("name", "title", "description", "behaviorHints"):
        val = s.get(chave)
        if isinstance(val, dict):
            fname = val.get("filename")
            if fname:
                partes.append(str(fname).strip())
        elif val:
            partes.append(str(val).strip())

    # Remove duplicações mantendo ordem
    unicas = []
    for p in partes:
        if p and p not in unicas:
            unicas.append(p)
    return " | ".join(unicas) if unicas else "1080p FHD (DUBLADO 🇧🇷)"


def escolher_melhor_stream(streams: list, apenas_pt: bool = True):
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
        rotulo = formatar_rotulo_stream(s)
        item = {"url": url, "rotulo": rotulo}
        if e_dublado(rotulo):
            candidatos_pt.append(item)
        else:
            outros.append(item)

    if candidatos_pt:
        candidatos_pt.sort(key=lambda x: _pontuacao_qualidade(x["rotulo"]), reverse=True)
        return candidatos_pt[0]

    if not apenas_pt and outros:
        outros.sort(key=lambda x: _pontuacao_qualidade(x["rotulo"]), reverse=True)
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


def buscar_streams_filme_addon(imdb_id: str):
    if not imdb_id or not ADDON_BASE_URL:
        return []
    url = f"{ADDON_BASE_URL}/stream/movie/{urllib.parse.quote(imdb_id)}.json"
    data = http_get_json(url)
    return data.get("streams", []) if isinstance(data, dict) else []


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


def resolver_qualidade_e_url(imdb_id: str, clip_reader: LeitorClipboard, ultimo_clip: str, urls_salvas: set, apenas_pt: bool):
    """Tenta buscar stream no addon e também permite capturar via clipboard do Stremio."""
    stream_addon = None
    if imdb_id:
        try:
            streams = buscar_streams_filme_addon(imdb_id)
            stream_addon = escolher_melhor_stream(streams, apenas_pt=apenas_pt)
            if stream_addon:
                print(f"🔎 Fonte encontrada no addon: {stream_addon['rotulo']}")
        except Exception as e:
            print(f"⚠️ Addon indisponível ou sem retorno direto ({e}).")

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