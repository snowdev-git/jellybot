import json
import os
import re
import time
import urllib.request
import urllib.parse

ARQUIVO_SAIDA = "links_stremio.json"

def ler_clipboard_windows():
    try:
        import tkinter as tk
        r = tk.Tk()
        r.withdraw()
        texto = r.clipboard_get()
        r.destroy()
        return texto.strip()
    except Exception:
        return ""

def carregar_json_existente():
    if os.path.exists(ARQUIVO_SAIDA):
        try:
            with open(ARQUIVO_SAIDA, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"itens": []}

def salvar_json(dados):
    with open(ARQUIVO_SAIDA, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2)

def main():
    print("=== COLETOR DE LINKS STREMIO -> JELLYBOT ===")
    tipo = input("Tipo de mídia (1 = Série, 2 = Filme): ").strip()
    tipo_str = "tv" if tipo == "1" else "movie"
    tmdb_id = input("Digite o TMDB ID (ex: 1405 para Dexter): ").strip()
    titulo = input("Nome da Série/Filme (ex: Dexter): ").strip()

    season = 1
    ep_atual = 1
    if tipo_str == "tv":
        season = int(input("Temporada (ex: 4): ").strip() or "1")
        ep_atual = int(input("Começar a partir de qual episódio? (ex: 1): ").strip() or "1")

    dados = carregar_json_existente()
    urls_salvas = {item["url"] for item in dados["itens"]}
    ultimo_clip = ler_clipboard_windows()

    print("\n[MONITORANDO ÁREA DE TRANSFERÊNCIA]")
    print("No Stremio, clique com o botão direito no stream Dublado -> 'Copiar link de transmissão'.")
    print("Cada link novo copiado será salvo automaticamente. Pressione Ctrl+C para encerrar.\n")

    try:
        while True:
            clip = ler_clipboard_windows()
            if clip and clip != ultimo_clip and clip.startswith("http"):
                ultimo_clip = clip
                if clip in urls_salvas:
                    print(f"⚠️ Link já capturado anteriormente, ignorando...")
                    continue

                item = {
                    "tipo": tipo_str,
                    "tmdb_id": str(tmdb_id),
                    "titulo": titulo,
                    "qualidade": "1080p FHD (DUBLADO 🇧🇷)",
                    "url": clip
                }

                if tipo_str == "tv":
                    item["season"] = season
                    item["episode"] = ep_atual
                    label = f"{titulo} S{season:02d}E{ep_atual:02d}"
                    ep_atual += 1
                else:
                    label = titulo

                dados["itens"].append(item)
                urls_salvas.add(clip)
                salvar_json(dados)
                print(f"✅ Salvo [{len(dados['itens'])}]: {label} -> {clip[:65]}...")

            time.sleep(0.8)
    except KeyboardInterrupt:
        print(f"\nFinalizado! Arquivo '{ARQUIVO_SAIDA}' pronto com {len(dados['itens'])} itens.")

if __name__ == "__main__":
    main()