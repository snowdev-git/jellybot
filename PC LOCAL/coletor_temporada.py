import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urljoin

ARQUIVO_SAIDA = "links_stremio.json"
ENV_FILE = ".env"
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "3755e8749d79c3d9b395e2041c281a52").strip()
ADDON_PADRAO = "https://froststream.cloutteam.com/usr_a48cee213ab294d6aa0f/manifest.json"
CONFIGURE_URL_PADRAO = "https://froststream.cloutteam.com/configure"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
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


def salvar_addon_no_env(url_base: str) -> None:
    if not url_base:
        return
    os.environ["ADDON_BASE_URL"] = url_base
    linhas = []
    if os.path.exists(ENV_FILE):
        try:
            with open(ENV_FILE, "r", encoding="utf-8") as f:
                linhas = f.readlines()
        except OSError:
            linhas = []

    atualizado = False
    novas_linhas = []
    for linha in linhas:
        if linha.startswith("ADDON_BASE_URL="):
            novas_linhas.append(f"ADDON_BASE_URL={url_base}\n")
            atualizado = True
        else:
            novas_linhas.append(linha)

    if not atualizado:
        if novas_linhas and not novas_linhas[-1].endswith("\n"):
            novas_linhas[-1] += "\n"
        novas_linhas.append(f"ADDON_BASE_URL={url_base}\n")

    try:
        with open(ENV_FILE, "w", encoding="utf-8") as f:
            f.writelines(novas_linhas)
    except OSError:
        pass


def pedir_link_addon_atualizado() -> str:
    atual = normalizar_url_addon(os.environ.get("ADDON_BASE_URL") or ADDON_PADRAO)
    print(f"\n🔗 Painel de configuração: {CONFIGURE_URL_PADRAO}")
    print(f"🔗 Link atual configurado: {atual}/manifest.json")
    digitado = input("Cole o link atualizado do addon (ou Enter para manter o atual): ").strip()
    base_final = normalizar_url_addon(digitado) if digitado else atual
    if base_final:
        salvar_addon_no_env(base_final)
        print(f"✅ Addon ativo: {base_final}")
    return base_final


def parse_intervalo_temporadas(texto_raw: str) -> list[int]:
    txt = str(texto_raw or "").strip()
    if not txt:
        return [1]

    m = re.match(r"^\s*(\d+)\s*(?:-|\.\.|a|até|to)\s*(\d+)\s*$", txt, flags=re.IGNORECASE)
    if m:
        inicio = max(1, int(m.group(1)))
        fim = max(1, int(m.group(2)))
        if fim < inicio:
            inicio, fim = fim, inicio
        return list(range(inicio, fim + 1))

    nums = re.findall(r"\d+", txt)
    if len(nums) >= 2:
        inicio, fim = max(1, int(nums[0])), max(1, int(nums[1]))
        if fim < inicio:
            inicio, fim = fim, inicio
        return list(range(inicio, fim + 1))

    if len(nums) == 1:
        return [max(1, int(nums[0]))]

    return [1]


def _ssl_context_para_url(url: str):
    u = str(url or "").lower()
    if "163.176.54.117" in u:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolver_redirecionamento(url: str, timeout: int = 12, max_hops: int = 6) -> str:
    atual = str(url or "").strip()
    if not atual.startswith(("http://", "https://")):
        return atual

    for _ in range(max_hops):
        try:
            ctx = _ssl_context_para_url(atual)
            handlers = [_NoRedirectHandler()]
            if ctx is not None:
                handlers.append(urllib.request.HTTPSHandler(context=ctx))
            opener = urllib.request.build_opener(*handlers)
            opener.addheaders = list(HEADERS.items())

            req = urllib.request.Request(atual, headers=HEADERS, method="HEAD")
            try:
                resp = opener.open(req, timeout=timeout)
            except urllib.error.HTTPError as e:
                if e.code in (301, 302, 303, 307, 308):
                    loc = (e.headers.get("Location") or "").strip()
                    if loc:
                        atual = urljoin(atual, loc)
                        continue
                    break
                if e.code in (403, 405, 501):
                    req_get = urllib.request.Request(atual, headers=HEADERS, method="GET")
                    resp = opener.open(req_get, timeout=timeout)
                else:
                    return url

            with resp:
                if resp.status in (301, 302, 303, 307, 308):
                    loc = (resp.headers.get("Location") or "").strip()
                    if not loc:
                        break
                    atual = urljoin(atual, loc)
                    continue

                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype:
                    return url
                return atual

        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                loc = (e.headers.get("Location") or "").strip()
                if loc:
                    atual = urljoin(atual, loc)
                    continue
            return url
        except Exception:
            return url

    return atual


def http_get_json(url: str, timeout: int = 12):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)


def carregar_json() -> dict:
    if os.path.exists(ARQUIVO_SAIDA):
        try:
            with open(ARQUIVO_SAIDA, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("itens"), list):
                    return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"itens": []}


def salvar_json(dados: dict) -> None:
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
            for part in [
                str(s.get("name", "")),
                str(s.get("title", "")),
                str(s.get("description", "")),
            ]
            if part and part.strip()
        )
        url_final = resolver_redirecionamento(url)
        item = {
            "url": url_final,
            "url_primaria": url,
            "rotulo": rotulo or "1080p FHD (DUBLADO 🇧🇷)",
        }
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


def obter_detalhes_serie_tmdb(tmdb_id: str) -> dict:
    url = (
        f"https://api.themoviedb.org/3/tv/{urllib.parse.quote(str(tmdb_id))}"
        f"?api_key={urllib.parse.quote(TMDB_API_KEY)}&language=pt-BR&append_to_response=external_ids"
    )
    return http_get_json(url)


def obter_episodios_temporada_tmdb(tmdb_id: str, season: int) -> list:
    url = (
        f"https://api.themoviedb.org/3/tv/{urllib.parse.quote(str(tmdb_id))}/season/{int(season)}"
        f"?api_key={urllib.parse.quote(TMDB_API_KEY)}&language=pt-BR"
    )
    data = http_get_json(url)
    return data.get("episodes", [])


def buscar_stream_addon(addon_base_url: str, imdb_id: str, season: int, episode: int):
    stream_id = f"{imdb_id}:{int(season)}:{int(episode)}"
    url = f"{addon_base_url}/stream/series/{urllib.parse.quote(stream_id)}.json"
    data = http_get_json(url)
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"Addon retornou erro: {data.get('error')}")
    streams = data.get("streams", []) if isinstance(data, dict) else []
    return escolher_melhor_stream(streams)


def ler_inteiro(mensagem: str, padrao: int = 1, minimo: int = 1) -> int:
    bruto = input(mensagem).strip()
    if not bruto:
        return padrao
    try:
        return max(minimo, int(bruto))
    except ValueError:
        return padrao


def main() -> None:
    print("=== COLETOR AUTOMÁTICO DE TEMPORADAS NO PC ===")
    if not TMDB_API_KEY:
        print("❌ TMDB_API_KEY não está definida.")
        return

    addon_base_url = pedir_link_addon_atualizado()
    if not addon_base_url:
        print("❌ URL do addon inválida.")
        return

    tmdb_id = input("TMDB ID da série (ex: 86831): ").strip()
    if not tmdb_id:
        print("❌ TMDB ID é obrigatório.")
        return

    intervalo_raw = input("Temporada ou intervalo (ex: 3 ou 1-4): ").strip() or "1"
    temporadas = parse_intervalo_temporadas(intervalo_raw)

    ep_inicio = ler_inteiro("A partir de qual episódio em cada temporada? [1]: ", padrao=1, minimo=1)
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
        print(f"🎬 Série identificada: {titulo} ({ano}) | IMDb: {imdb_id or 'N/A'}")
        print(f"📚 Temporadas selecionadas: {temporadas}")
    except Exception as e:
        print(f"❌ Erro ao consultar TMDB para o ID {tmdb_id}: {e}")
        return

    if not imdb_id:
        imdb_id = input("IMDb ID da série (ex: tt9561862): ").strip()

    if not imdb_id:
        print("❌ Sem IMDb ID não é possível consultar o addon.")
        return

    dados = carregar_json()
    ja_existentes_media_id = {
        f"{item.get('tipo')}_{item.get('tmdb_id')}_s{int(item.get('season', 0)):02d}e{int(item.get('episode', 0)):02d}"
        for item in dados["itens"]
        if item.get("tipo") == "tv"
    }

    adicionados = 0

    for season in temporadas:
        print(f"\n--- Temporada {season:02d} ---")
        try:
            episodios = obter_episodios_temporada_tmdb(tmdb_id, season)
        except Exception as e:
            print(f"❌ Erro ao buscar episódios da Temporada {season:02d} no TMDB: {e}")
            episodios = []

        if not episodios:
            qtd = ler_inteiro(
                f"Quantos episódios tentar consultar na Temporada {season:02d}? [10]: ",
                padrao=10,
                minimo=1,
            )
            episodios = [{"episode_number": n, "name": f"Episódio {n}"} for n in range(ep_inicio, ep_inicio + qtd)]

        for ep in episodios:
            ep_num = int(ep.get("episode_number", 0))
            if ep_num < ep_inicio:
                continue

            media_chave = f"tv_{tmdb_id}_s{season:02d}e{ep_num:02d}"
            if media_chave in ja_existentes_media_id:
                print(f"⏭️ S{season:02d}E{ep_num:02d} já está no {ARQUIVO_SAIDA}, pulando.")
                continue

            try:
                escolhido = buscar_stream_addon(addon_base_url, imdb_id, season, ep_num)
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
                dados["itens"].append(
                    {
                        "tipo": "tv",
                        "tmdb_id": str(tmdb_id),
                        "titulo": titulo,
                        "ano": ano,
                        "season": season,
                        "episode": ep_num,
                        "qualidade": qualidade_final,
                        "url": escolhido["url"],
                        "url_primaria": escolhido["url_primaria"],
                    }
                )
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