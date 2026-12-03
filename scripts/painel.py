#!/usr/bin/env python3
"""Painel web do cluster local: ./tp painel [porta].

Lê o que o ./tp já grava em .run/ (cluster.env, n<id>.pid e logs/n<id>.log) e serve uma página
em http://127.0.0.1:<porta> que se atualiza sozinha. Não fala gRPC com os nós e não muda nada no
cluster, exceto pelos botões da página, que só chamam ./tp kill, ./tp start, ./tp up e ./tp down.

Só biblioteca padrão do Python 3, para rodar em qualquer máquina do grupo sem instalar nada.
"""
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUN = ROOT / ".run"
LOGS = RUN / "logs"
TP = ROOT / "tp"
PAGE = Path(__file__).resolve().parent / "painel.html"

LINE = re.compile(r"^(\d\d:\d\d:\d\d\.\d{3}) \[N(\d+)\]\[L=(\d+)\] (.*)$")
RESTART = re.compile(r"^--- \(re\)início (\d\d:\d\d:\d\d) ---$")
ROUTE = re.compile(r"(?:LÍDER: nova melhor rota|FIM: melhor rota) = (\d+) \[([\d, ]+)\]")

# Linhas que viram evento na lista da página: (regex, tipo usado na cor)
EVENTS = [
    (re.compile(r"CAIU"), "queda"),
    (re.compile(r"Novo líder"), "lider"),
    (re.compile(r"Eleição iniciada|não responde há"), "eleicao"),
    (re.compile(r"Sincronização|Réplica atualizada|retomando"), "replica"),
    (re.compile(r"CONFLITO"), "conflito"),
    (re.compile(r"inacessível|voltou a responder"), "rede"),
    (re.compile(r"^FIM|LÍDER: \d+ rodada"), "fim"),
    (re.compile(r"ERRO"), "queda"),
]


# ------------------------------------------------------------------ instância TSP

class JavaRandom:
    """java.util.Random (LCG de 48 bits): mesma semente => mesmas cidades que o TspInstance.random."""

    def __init__(self, seed):
        self.seed = (seed ^ 0x5DEECE66D) & ((1 << 48) - 1)

    def _next(self, bits):
        self.seed = (self.seed * 0x5DEECE66D + 0xB) & ((1 << 48) - 1)
        return self.seed >> (48 - bits)

    def next_double(self):
        return ((self._next(26) << 27) + self._next(27)) * (1.0 / (1 << 53))


def coords(env):
    tsp = env.get("TSP_FILE", "")
    if tsp:
        pts, inside = [], False
        for line in Path(tsp).read_text().splitlines():
            t = line.strip()
            if not inside:
                inside = t == "NODE_COORD_SECTION"
                continue
            if not t or t.startswith("#"):
                continue
            if t == "EOF" or t.endswith("_SECTION"):
                break
            parts = t.split()
            pts.append([float(parts[1]), float(parts[2])])
        return pts, Path(tsp).stem
    n, seed = int(env.get("CITIES", 60)), int(env.get("SEED", 42))
    rnd = JavaRandom(seed)
    pts = []
    for _ in range(n):
        x = rnd.next_double() * 1000
        y = rnd.next_double() * 1000
        pts.append([x, y])
    return pts, f"aleatória ({n} cidades, semente {seed})"


# ------------------------------------------------------------------ leitura do .run

def read_env():
    env = {}
    f = RUN / "cluster.env"
    if f.exists():
        for line in f.read_text().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                if k != "TOKEN":
                    parts = shlex.split(v)
                    env[k] = parts[0] if parts else ""
    return env


def pid_alive(node):
    try:
        pid = int((RUN / f"n{node}.pid").read_text().strip())
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


_coord_cache = {}
FLOW_WINDOW_MS = 12_000  # a página reproduz as mensagens com ~1,5 s de atraso; manda só as recentes


def ms(hora):
    h, m, rest = hora.split(":")
    return (int(h) * 3600 + int(m) * 60) * 1000 + round(float(rest) * 1000)


def state():
    env = read_env()
    if not env:
        return {"ativo": False}
    key = (env.get("TSP_FILE"), env.get("CITIES"), env.get("SEED"))
    if key not in _coord_cache:
        _coord_cache.clear()
        _coord_cache[key] = coords(env)
    pts, instance = _coord_cache[key]

    n_nodes = int(env.get("NODES", 4))
    nodes, events, all_lines = {}, [], []
    best_by_round, route, route_time = {}, None, ""
    last_start = ("", None, 0, 0, [])  # (hora, líder, rodada, total, participantes)
    finished_at = ""
    flow = []  # mensagens recentes para a animação: (ms, tipo, nó, extra)
    for i in range(1, n_nodes + 1):
        nd = {"id": i, "vivo": pid_alive(i), "lider_visto": None, "rodada": 0, "melhor_local": None,
              "na_sc": False, "ultima_sc": "", "entradas_sc": 0, "versao": None, "lamport": 0, "conflitos": 0}
        nodes[i] = nd
        f = LOGS / f"n{i}.log"
        if not f.exists():
            continue
        for raw in f.read_text(errors="replace").splitlines():
            m = RESTART.match(raw.strip())
            if m:
                nd["na_sc"] = False
                events.append({"hora": m.group(1) + ".000", "no": i, "tipo": "inicio", "texto": "processo (re)iniciado"})
                continue
            m = LINE.match(raw)
            if not m:
                continue
            hora, lam, msg = m.group(1), int(m.group(3)), m.group(4)
            t = ms(hora)
            nd["lamport"] = lam
            if msg.startswith("Rodada "):
                r = re.match(r"Rodada (\d+): (.*)", msg)
                if r:
                    rest = r.group(2)
                    kind = "entrou" if rest.startswith("ENTROU") else "saiu" if rest.startswith("SAIU") \
                        else "pede" if rest.startswith("melhor local") else None
                    if kind:
                        flow.append({"t": t, "tipo": kind, "no": i, "rodada": int(r.group(1))})
                    if rest.startswith("ENTROU"):
                        nd["na_sc"] = True
                        nd["ultima_sc"] = hora
                        nd["entradas_sc"] += 1
                    elif rest.startswith("SAIU"):
                        nd["na_sc"] = False
                    elif rest.startswith("melhor local"):
                        nd["rodada"] = int(r.group(1))
                        nd["melhor_local"] = int(rest.rsplit("=", 1)[1])
                continue
            if "CAIU" in msg:
                nd["na_sc"] = False
            v = re.search(r"v(\d+)/N(\d+)", msg)
            if v and ("réplica em" in msg or "Réplica atualizada" in msg or msg.startswith("FetchState")):
                nd["versao"] = f"v{v.group(1)}/N{v.group(2)}"
            lv = re.match(r"Novo líder: N(\d+)", msg)
            if lv:
                nd["lider_visto"] = int(lv.group(1))
            if "CONFLITO" in msg:
                nd["conflitos"] += 1
            s = re.match(r"LÍDER: iniciando rodada (\d+)/(\d+) com nós \[([\d, ]*)\]", msg)
            if s:
                flow.append({"t": t, "tipo": "start", "no": i, "rodada": int(s.group(1)),
                             "alvos": [int(x) for x in s.group(3).split(",") if x.strip()]})
            if "Novo líder" in msg or "Eleição iniciada" in msg or "CAIU" in msg:
                flow.append({"t": t, "tipo": "lider" if "Novo" in msg else "queda" if "CAIU" in msg else "eleicao", "no": i})
            if s and hora >= last_start[0]:
                parts = [int(x) for x in s.group(3).split(",") if x.strip()]
                last_start = (hora, i, int(s.group(1)), int(s.group(2)), parts)
            c = re.match(r"LÍDER: rodada (\d+) concluída; melhor global = (\d+)", msg)
            if c:
                best_by_round[int(c.group(1))] = int(c.group(2))
            rm = ROUTE.search(msg)
            if rm and hora >= route_time:
                route_time = hora
                route = {"custo": int(rm.group(1)), "cidades": [int(x) for x in rm.group(2).split(",")]}
            if msg.startswith("FIM"):
                finished_at = max(finished_at, hora)
            for rx, kind in EVENTS:
                if rx.search(msg):
                    events.append({"hora": hora, "no": i, "tipo": kind, "texto": msg[:140]})
                    break

    now = datetime.now()
    agora = ((now.hour * 60 + now.minute) * 60 + now.second) * 1000 + now.microsecond // 1000
    flow = sorted((f for f in flow if agora - f["t"] <= FLOW_WINDOW_MS), key=lambda f: f["t"])
    leader = last_start[1] if last_start[1] and nodes[last_start[1]]["vivo"] else None
    events.sort(key=lambda e: e["hora"])
    rounds = sorted(best_by_round.items())
    return {
        "ativo": True,
        "instancia": instance,
        "cidades": pts,
        "rota": route,
        "lider": leader,
        "rodada": last_start[2],
        "total_rodadas": last_start[3] or int(env.get("ROUNDS", 0)),
        "participantes": last_start[4],
        "terminou": bool(finished_at) and finished_at >= last_start[0],
        "melhor_por_rodada": rounds,
        "nos": list(nodes.values()),
        "eventos": events[-40:][::-1],
        "agora": agora,
        "fluxo": flow,
    }


# ------------------------------------------------------------------ ações dos botões

def action(body):
    kind = body.get("acao")
    if kind in ("kill", "start"):
        node = int(body.get("no", 0))
        cmd = [str(TP), kind, str(node)]
    elif kind == "up":
        # Rodadas de ~1,3 s (-i alto): a animação da rede mostra uma seção crítica de cada vez e
        # precisa de ~1 s por rodada para acompanhar sem pular. O ./tp bench mede com rodadas curtas.
        if body.get("instancia") == "aleatoria":
            inst = ["-c", "150", "-i", "300"]
        else:
            inst = ["-f", str(ROOT / "data" / "berlin52.tsp"), "-i", "2000"]
        cmd = [str(TP), "up", "-n", "4", "-r", "400", "-a", "40", *inst, "-d", "2000"]
    elif kind == "down":
        cmd = [str(TP), "down"]
    else:
        return 400, {"ok": False, "saida": "ação desconhecida"}
    # up compila o JAR na primeira vez; o resto é instantâneo
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=300,
                       env={**os.environ, "NO_COLOR": "1"})
    out = re.sub(r"\x1b\[[0-9;]*m", "", p.stdout + p.stderr).strip()
    return 200, {"ok": p.returncode == 0, "saida": out[-600:]}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/":
            self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/estado":
            try:
                self._send(200, state())
            except Exception as e:  # log no meio da escrita, arquivo sumindo no ./tp up...
                self._send(200, {"ativo": False, "erro": str(e)})
        else:
            self._send(404, {"erro": "não encontrado"})

    def do_POST(self):
        if self.path != "/api/acao":
            return self._send(404, {"erro": "não encontrado"})
        # Só aceita a própria página: impede outro site aberto no navegador de mandar ações.
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        if origin and origin != f"http://{host}":
            return self._send(403, {"ok": False, "saida": "origem recusada"})
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            code, resp = action(body)
        except (ValueError, subprocess.TimeoutExpired) as e:
            code, resp = 400, {"ok": False, "saida": str(e)}
        self._send(code, resp)

    def log_message(self, *args):
        pass  # sem uma linha por requisição no terminal


def main():
    args = [a for a in sys.argv[1:] if a != "--abrir"]
    port = int(args[0]) if args else 8080
    server = None
    for p in range(port, port + 20):  # porta ocupada por outro programa: tenta a seguinte
        try:
            server = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            break
        except OSError:
            continue
    if server is None:
        sys.exit(f"nenhuma porta livre entre {port} e {port + 19}")
    url = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"Painel em {url}  (Ctrl+C para sair)", flush=True)
    if "--abrir" in sys.argv:
        import webbrowser
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
