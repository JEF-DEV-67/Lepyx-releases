"""Send only a verified, public release hint. Dry run unless --send is explicit."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
from pathlib import Path
import re
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

REPO = "JEF-DEV-67/Lepyx-releases"
API = f"https://api.github.com/repos/{REPO}/releases"
ABIS = {"arm64-v8a", "armeabi-v7a"}
TAG = re.compile(r"v(\d{1,6}\.\d{1,6}\.\d{1,6}(-beta\.[1-9]\d{0,5})?)", re.ASCII)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def get(url):
    with urlopen(Request(url, headers={"Accept": "application/vnd.github+json",
                                      "User-Agent": "Klipstow-Android"}), timeout=10) as response:
        return json.load(response)


def available(asset):
    # A leitura parcial passa pela URL pública e pelo mesmo redirecionamento usado no celular.
    request = Request(asset["browser_download_url"], headers={"Range": "bytes=0-3"})
    with urlopen(request, timeout=12) as response:
        require(response.status in (200, 206) and response.read(4) == b"PK\x03\x04",
                "O anexo ainda não é um APK acessível")
        if response.status == 206:
            require(response.headers.get("Content-Range") == f"bytes 0-3/{asset['size']}", "Intervalo incorreto")
        else:
            require(int(response.headers.get("Content-Length", 0)) == asset["size"], "Tamanho incorreto")


def prepare(release, catalog, latest, check=available, now=None):
    match = TAG.fullmatch(release["tag_name"])
    require(match and release["draft"] is False, "Tag inválida ou rascunho")
    version, beta = match[1], bool(match[2])
    require(release["prerelease"] is beta, "Canal incompatível com a tag")
    require((release["name"] or "").strip() and (release["body"] or "").strip(), "Sem título ou notas")
    stamp = int(datetime.fromisoformat(release["published_at"].replace("Z", "+00:00")).timestamp())
    if now is not None:
        require(-300 <= now - stamp < 86400, "Evento antigo ou do futuro")
    visible = next((item for item in catalog if item["id"] == release["id"]), None)
    fields = ("tag_name", "draft", "prerelease", "published_at", "body", "name")
    require(visible and all(visible[k] == release[k] for k in fields), "Catálogo ainda não sincronizado")
    if not beta:
        require(latest["id"] == release["id"] and all(latest[k] == release[k] for k in fields),
                "Esta não é a versão estável atual")
    assets = [a for a in release["assets"] if a["name"].endswith(".apk")]
    require(len(assets) == 2, "Esperava dois APKs")
    for item in [visible] if beta else [visible, latest]:
        for asset in assets:
            require(any(all(other.get(k) == asset[k] for k in
                            ("id", "name", "size", "state", "digest", "browser_download_url"))
                        for other in item["assets"]), "Anexos ainda ausentes do catálogo")
    abis, codes, prefixes = set(), set(), set()
    for asset in assets:
        name = asset["name"]
        parts = re.fullmatch(r"([A-Za-z0-9._-]+)-" + re.escape(version)
                             + r"-vc([1-9][0-9]{0,9})-(arm64-v8a|armeabi-v7a)\.apk", name)
        require(parts and asset["state"] == "uploaded" and asset["size"] > 0, "APK incompleto")
        require(re.fullmatch(r"sha256:[0-9a-f]{64}", asset["digest"] or ""), "Hash ausente")
        require(asset["browser_download_url"] == f"https://github.com/{REPO}/releases/download/v{version}/{name}",
                "Origem do APK incorreta")
        prefixes.add(parts[1])
        codes.add(int(parts[2]))
        abis.add(parts[3])
    require(abis == ABIS and len(codes) == len(prefixes) == 1, "Os APKs não representam a mesma versão")
    code = codes.pop()
    require(code <= 2_100_000_000, "Código fora do limite Android")
    others = (int(c) for r in catalog if r["id"] != release["id"] and not r["draft"]
              and (beta or not r["prerelease"]) for a in r["assets"] if a["name"].endswith(".apk")
              for c in re.findall(r"-vc([0-9]+)-", a["name"]))
    require(code > max(others, default=0), "Já existe código igual ou maior no canal")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(check, assets))
    channel = "beta" if beta else "stable"
    topic = f"nabbit_android_{channel}"
    # Sem o campo notification. O serviço Android decide localmente se o alerta é elegível.
    return {"message": {"topic": topic, "android": {
        "priority": "HIGH", "ttl": "86400s", "collapse_key": topic,
        "restricted_package_name": "com.nabbit.app",
    }, "data": {
        "type": "android-release-v1", "package": "com.nabbit.app", "channel": channel,
        "version": version, "versionCode": str(code), "publishedAt": str(stamp),
    }}}


def send(payload, project, access_token):
    require(re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project) and access_token,
            "Configure a identidade federada e o projeto do Firebase")
    url = f"https://fcm.googleapis.com/v1/projects/{project}/messages:send"
    request = Request(url, data=json.dumps(payload).encode(), headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + access_token,
    })
    with urlopen(request, timeout=15) as response:
        require(json.load(response)["name"].startswith(f"projects/{project}/messages/"),
                "O FCM não confirmou o envio")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--release-id", type=int, required=True)
    parser.add_argument("--send", action="store_true")
    args = parser.parse_args()
    if args.send:
        require(os.environ.get("GITHUB_REPOSITORY") == REPO and os.environ.get("GITHUB_EVENT_NAME") == "release",
                "Envio restrito ao evento release")
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        require(event["action"] == "published" and event["release"]["id"] == args.release_id and
                event["release"]["draft"] is False, "É necessário o evento published desta versão")
    # Repetições limitadas dentro do evento para a propagação do catálogo e do CDN.
    for delay in (0, 2, 4, 8, 16):
        time.sleep(delay)
        try:
            release = get(f"{API}/{args.release_id}")
            require(release["id"] == args.release_id, "Release incorreta")
            catalog = get(API + "?per_page=30")
            latest = None if release["prerelease"] else get(API + "/latest")
            message = prepare(release, catalog, latest, now=time.time() if args.send else None)
            break
        except (KeyError, TypeError, ValueError, URLError, TimeoutError):
            if delay == 16:
                raise
    print("Publicação conferida", message["message"]["data"], "UTC epoch", int(time.time()))
    if args.send:
        send(message, os.environ["FIREBASE_PROJECT_ID"], os.environ["FCM_ACCESS_TOKEN"])
        print("FCM aceitou a mensagem em UTC epoch", int(time.time()))
    else:
        print("Simulação local sem envio")


if __name__ == "__main__":
    main()
