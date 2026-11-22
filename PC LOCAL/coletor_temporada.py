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

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json,text/plain,*/*"
}


def http_get_json(url: str, timeout: int = 12):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)


def carregar_json():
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


def escolher_melhor_stream(streams: list):
    if not isinstance(streams, list) or not streams:
        return None

    candidatos_dublados = []
    outros = []

    for s in streams:
        if not isinstance(s, dict):
            continue
        url = str(s.get("url") or "").strip()
        if not url.startswith("http"):
            continue
        rotulo = " | ".join(
            part.strip()
            for part in [str(s.get("name", "")), str(s.get("title", "")), str(s.get("description", ""))]
            if part and part.strip()
        )
        item = {"url": url, "rotulo": rotulo or "1080p FHD (DUBLADO 🇧🇷)"}
        if e_dublado(rotulo):
            candidatos_dublados.append(item)
        else:
            outros.append(item)

    if candidatos_dublados:
        candidatos_dublados.sort(key=lambda x: _pontuacao_qualidade(x["rotulo"]), reverse=True)
        return candidatos_dublados[0]

    if outros:
        outros.sort(key=lambda x: _pontuacao_qualidade(x["rotulo"]), reverse=True)
        return outros[0]

    return None


def obter_detalhes_serie_tmdb(tmdb_id: str):
    url = (
        f"https://api.themoviedb.org/3/tv/{urllib.parse.quote(str(tmdb_id))}"
        f"?api_key={urllib.parse.quote(TMDB_API_KEY)}&language=pt-BR&append_to_response=external_ids"
    )
    return http_get_json(url)


def obter_episodios_temporada_tmdb(tmdb_id: str, season: int):
    url = (
        f"https://api.themoviedb.org/3/tv/{urllib.parse.quote(str(tmdb_id))}/season/{int(season)}"
        f"?api_key={urllib.parse.quote(TMDB_API_KEY)}&language=pt-BR"
    )
    data = http_get_json(url)
    return data.get("episodes", [])


def buscar_stream_addon(imdb_id: str, season: int, episode: int):
    stream_id = f"{imdb_id}:{int(season)}:{int(episode)}"
    url = f"{ADDON_BASE_URL}/stream/series/{urllib.parse.quote(stream_id)}.json"
    data = http_get_json(url)
    streams = data.get("streams", []) if isinstance(data, dict) else []
    return escolher_melhor_stream(streams)


def main():
    print("=== COLETOR AUTOMÁTICO DE TEMPORADA NO PC ===")
    if not TMDB_API_KEY:
        print("❌ TMDB_API_KEY não está definida.")
        return

    tmdb_id = input("TMDB ID da série (ex: 86831): ").strip()
    if not tmdb_id:
        print("❌ TMDB ID é obrigatório.")
        return

    season = int(input("Temporada (ex: 3): ").strip() or "1")
    ep_inicio = int(input("A partir de qual episódio? [1]: ").strip() or "1")
    apenas_dublado = (input("Exigir apenas Dublado / Português? (s/n) [s]: ").strip().lower() or "s") == "s"

    try:
        detalhes = obter_detalhes_serie_tmdb(tmdb_id)
        nome_raw = str(detalhes.get("name") or "").strip()
        if not nome_raw:
            print(f"❌ Não foi possível obter o título oficial no TMDB para o ID {tmdb_id}.")
            return
        titulo = re.sub(r'[\\/*?:"<>|]', "", nome_raw).strip()
        ano = str(detalhes.get("first_air_date") or "0000")[:4]
        imdb_id = str((detalhes.get("external_ids") or {}).get("imdb_id") or "").strip()
        episodios = obter_episodios_temporada_tmdb(tmdb_id, season)
        print(f"🎬 Série identificada: {titulo} ({ano}) | IMDb: {imdb_id or 'N/A'}")
    except Exception as e:
        print(f"❌ Erro ao consultar TMDB para o ID {tmdb_id}: {e}")
        return

    if not imdb_id:
        imdb_id = input("IMDb ID da série (ex: tt9561862): ").strip()

    if not imdb_id:
        print("❌ Sem IMDb ID não é possível consultar o addon.")
        return

    if not episodios:
        qtd = int(input("Quantos episódios tentar consultar? [10]: ").strip() or "10")
        episodios = [{"episode_number": n, "name": f"Episódio {n}"} for n in range(ep_inicio, ep_inicio + qtd)]

    dados = carregar_json()
    ja_existentes_media_id = {
        f"{item.get('tipo')}_{item.get('tmdb_id')}_s{int(item.get('season', 0)):02d}e{int(item.get('episode', 0)):02d}"
        for item in dados["itens"]
        if item.get("tipo") == "tv"
    }

    adicionados = 0
    for ep in episodios:
        ep_num = int(ep.get("episode_number", 0))
        if ep_num < ep_inicio:
            continue

        media_chave = f"tv_{tmdb_id}_s{season:02d}e{ep_num:02d}"
        if media_chave in ja_existentes_media_id:
            print(f"⏭️ S{season:02d}E{ep_num:02d} já está no {ARQUIVO_SAIDA}, pulando.")
            continue

        try:
            escolhido = buscar_stream_addon(imdb_id, season, ep_num)
            if not escolhido:
                print(f"⚠️ S{season:02d}E{ep_num:02d}: sem stream retornado.")
                continue

            if apenas_dublado and not e_dublado(escolhido["rotulo"]):
                print(f"⚠️ S{season:02d}E{ep_num:02d}: não identificado como Dublado/Português, pulando.")
                continue

            qualidade_final = (
                escolhido["rotulo"]
                if e_dublado(escolhido["rotulo"])
                else "1080p FHD (DUBLADO 🇧🇷)"
            )
            dados["itens"].append({
                "tipo": "tv",
                "tmdb_id": str(tmdb_id),
                "titulo": titulo,
                "ano": ano,
                "season": season,
                "episode": ep_num,
                "qualidade": qualidade_final,
                "url": escolhido["url"]
            })
            ja_existentes_media_id.add(media_chave)
            adicionados += 1
            salvar_json(dados)
            print(f"✅ S{season:02d}E{ep_num:02d} coletado ({qualidade_final[:45]}).")
            time.sleep(0.4)
        except Exception as e:
            print(f"❌ Erro ao coletar S{season:02d}E{ep_num:02d}: {e}")

    print(f"\nConcluído! {adicionados} episódio(s) novo(s) salvo(s) em '{ARQUIVO_SAIDA}'.")


if __name__ == "__main__":
    main()