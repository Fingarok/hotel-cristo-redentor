"""Sistema do hotel: servidor local que guarda tudo em SQLite (hotel.db, nesta pasta).

Só aceita conexões deste próprio computador. Abra pelo iniciar.bat.
"""
import datetime
import json
import os
import re
import socket
import sqlite3
import threading
import time
import traceback
import unicodedata
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PASTA = os.path.dirname(os.path.abspath(__file__))
BANCO = os.path.join(PASTA, "hotel.db")
BACKUPS = os.path.join(PASTA, "backups")
DIAS_DE_BACKUP = 30
PORTA = int(os.environ.get("HOTEL_PORTA", "8000"))
ENDERECO = f"http://localhost:{PORTA}/"
QUARTOS = range(1, 23)
LIMITE_CORPO = 20 * 1024 * 1024

# Arquivos que a página pode pedir; nada além disso é servido.
ARQUIVOS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/jspdf.umd.min.js": ("jspdf.umd.min.js", "text/javascript; charset=utf-8"),
}
# Recusa pedidos com outro endereço: impede que um site da internet use o navegador para ler os dados.
HOSTS_ACEITOS = {f"localhost:{PORTA}", f"127.0.0.1:{PORTA}"}


class Recusado(Exception):
    def __init__(self, status, mensagem):
        super().__init__(mensagem)
        self.status = status
        self.mensagem = mensagem


# ---------- banco ----------

def conectar():
    c = sqlite3.connect(BANCO, timeout=15)
    c.row_factory = sqlite3.Row
    return c


def criar_banco():
    c = conectar()
    with c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS quartos (
                numero INTEGER PRIMARY KEY,
                dados  TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS historico (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                quarto  INTEGER NOT NULL,
                nome    TEXT,
                cpf     TEXT,
                entrada TEXT,
                saida   TEXT,
                dados   TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS historico_quarto ON historico (quarto);
            -- Cadastro de hóspedes: alimentado a cada ficha salva, usado para preencher quem volta.
            CREATE TABLE IF NOT EXISTS hospedes (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                cpf        TEXT UNIQUE,
                nome       TEXT NOT NULL,
                tel        TEXT,
                atualizado TEXT NOT NULL
            );
            """
        )
    c.close()


def digitos(valor):
    return re.sub(r"\D", "", str(valor or ""))


def mascara_cpf(d):
    return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}" if len(d) == 11 else d


def sem_acento(texto):
    t = unicodedata.normalize("NFD", str(texto or ""))
    return "".join(ch for ch in t if unicodedata.category(ch) != "Mn").lower()


def pessoas(ficha):
    if not ficha.get("nome"):
        return []
    outros = ficha.get("outros") if isinstance(ficha.get("outros"), list) else []
    return [ficha] + [p for p in outros if isinstance(p, dict)]


def cpfs(ficha):
    return {d for d in (digitos(p.get("cpf")) for p in pessoas(ficha)) if len(d) == 11}


def numero_quarto(valor):
    try:
        n = int(valor)
    except (TypeError, ValueError):
        raise Recusado(400, "Quarto inválido.")
    if n not in QUARTOS:
        raise Recusado(400, "Quarto inválido.")
    return n


def registrar_hospedes(c, ficha):
    agora = datetime.datetime.now(datetime.timezone.utc).isoformat()
    for p in pessoas(ficha):
        nome = str(p.get("nome") or "").strip()
        if not nome:
            continue
        cpf = digitos(p.get("cpf"))
        tel = str(p.get("tel") or "").strip()
        if len(cpf) == 11:
            c.execute(
                """INSERT INTO hospedes (cpf, nome, tel, atualizado) VALUES (?, ?, ?, ?)
                   ON CONFLICT (cpf) DO UPDATE SET
                     nome = excluded.nome,
                     tel = CASE WHEN excluded.tel <> '' THEN excluded.tel ELSE hospedes.tel END,
                     atualizado = excluded.atualizado""",
                (cpf, nome, tel, agora),
            )
        elif not c.execute(
            "SELECT 1 FROM hospedes WHERE cpf IS NULL AND nome = ? COLLATE NOCASE", (nome,)
        ).fetchone():
            c.execute(
                "INSERT INTO hospedes (cpf, nome, tel, atualizado) VALUES (NULL, ?, ?, ?)",
                (nome, tel, agora),
            )


def salvar_quarto(c, n, ficha):
    c.execute(
        "INSERT INTO quartos (numero, dados) VALUES (?, ?) "
        "ON CONFLICT (numero) DO UPDATE SET dados = excluded.dados",
        (n, json.dumps(ficha, ensure_ascii=False)),
    )
    registrar_hospedes(c, ficha)
    if isinstance(ficha.get("reserva"), dict):
        registrar_hospedes(c, ficha["reserva"])  # quem reservou também entra no cadastro


def inserir_historico(c, n, estadia):
    estadia = {k: v for k, v in estadia.items() if k not in ("id", "agora", "limpeza", "indisponivel")}
    estadia["quarto"] = n
    cur = c.execute(
        "INSERT INTO historico (quarto, nome, cpf, entrada, saida, dados) VALUES (?, ?, ?, ?, ?, ?)",
        (n, estadia.get("nome"), estadia.get("cpf"), estadia.get("entrada"), estadia.get("saida"),
         json.dumps(estadia, ensure_ascii=False)),
    )
    registrar_hospedes(c, estadia)
    return cur.lastrowid


def ficha_vazia(ficha):
    return not any(ficha.get(k) for k in ("nome", "notas", "indisponivel", "limpeza", "reserva"))


def estado(c):
    quartos = {str(r["numero"]): json.loads(r["dados"]) for r in c.execute("SELECT numero, dados FROM quartos")}
    historico = [dict(json.loads(r["dados"]), id=r["id"]) for r in c.execute("SELECT id, dados FROM historico")]
    return {"quartos": quartos, "historico": historico}


def buscar_por_cpf(c, cpf):
    linha = c.execute("SELECT nome, tel FROM hospedes WHERE cpf = ?", (cpf,)).fetchone()
    if not linha:
        return {}
    visitas, ultima = 0, None
    for r in c.execute("SELECT quarto, saida, dados FROM historico"):
        if cpf in cpfs(json.loads(r["dados"])):
            visitas += 1
            if ultima is None or (r["saida"] or "") > (ultima["saida"] or ""):
                ultima = {"quarto": r["quarto"], "saida": r["saida"]}
    agora = None
    for r in c.execute("SELECT numero, dados FROM quartos"):
        if cpf in cpfs(json.loads(r["dados"])):
            agora = r["numero"]
    return {"nome": linha["nome"], "cpf": mascara_cpf(cpf), "tel": linha["tel"] or "",
            "visitas": visitas, "ultima": ultima, "agora": agora}


def buscar_por_nome(c, texto):
    alvo = sem_acento(texto).strip()
    if len(alvo) < 2:
        return []
    achados = []
    for r in c.execute("SELECT nome, cpf, tel FROM hospedes ORDER BY atualizado DESC"):
        if alvo in sem_acento(r["nome"]):
            achados.append({"nome": r["nome"], "cpf": mascara_cpf(r["cpf"] or ""), "tel": r["tel"] or ""})
            if len(achados) == 8:
                break
    return achados


def importar(c, pacote):
    if not isinstance(pacote, dict) or pacote.get("sistema") != "hotel":
        raise Recusado(400, "O arquivo não é uma exportação do sistema do hotel.")
    quartos = pacote.get("quartos") if isinstance(pacote.get("quartos"), dict) else {}
    historico = pacote.get("historico") if isinstance(pacote.get("historico"), list) else []
    total = {"quartos": 0, "historico": 0, "ignorados": 0}
    for chave, ficha in quartos.items():
        try:
            n = numero_quarto(chave)
        except Recusado:
            continue
        if not isinstance(ficha, dict) or ficha_vazia(ficha):
            continue
        aqui = c.execute("SELECT dados FROM quartos WHERE numero = ?", (n,)).fetchone()
        if aqui and not ficha_vazia(json.loads(aqui["dados"])):
            total["ignorados"] += 1  # o quarto já tem dados neste sistema: mantém os daqui
            continue
        salvar_quarto(c, n, ficha)
        total["quartos"] += 1
    for estadia in historico:
        if not isinstance(estadia, dict) or not estadia.get("nome"):
            continue
        try:
            n = numero_quarto(estadia.get("quarto"))
        except Recusado:
            continue
        repetido = c.execute(
            "SELECT 1 FROM historico WHERE quarto = ? AND nome = ? "
            "AND IFNULL(entrada, '') = ? AND IFNULL(saida, '') = ?",
            (n, estadia.get("nome"), estadia.get("entrada") or "", estadia.get("saida") or ""),
        ).fetchone()
        if repetido:
            total["ignorados"] += 1
            continue
        inserir_historico(c, n, estadia)
        total["historico"] += 1
    return total


# ---------- cópia de segurança ----------

def fazer_backup():
    os.makedirs(BACKUPS, exist_ok=True)
    destino = os.path.join(BACKUPS, f"hotel-{datetime.date.today().isoformat()}.db")
    if os.path.exists(destino):
        return
    temporario = destino + ".tmp"
    origem, copia = conectar(), sqlite3.connect(temporario)
    try:
        origem.backup(copia)
    finally:
        copia.close()
        origem.close()
    os.replace(temporario, destino)
    antigos = sorted(f for f in os.listdir(BACKUPS) if re.fullmatch(r"hotel-\d{4}-\d\d-\d\d\.db", f))
    for nome in antigos[:-DIAS_DE_BACKUP]:
        os.remove(os.path.join(BACKUPS, nome))


def rotina_de_backup():
    while True:
        try:
            fazer_backup()
        except Exception:
            print("Não foi possível fazer a cópia de segurança de hoje:")
            traceback.print_exc()
        time.sleep(3600)


# ---------- servidor ----------

class Pedido(BaseHTTPRequestHandler):
    server_version = "SistemaHotel"
    sys_version = ""

    def log_message(self, *args):
        pass

    def responder(self, status, corpo, tipo="application/json; charset=utf-8"):
        if not isinstance(corpo, bytes):
            corpo = json.dumps(corpo, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(corpo)

    def conferir_origem(self, api):
        if self.headers.get("Host") not in HOSTS_ACEITOS:
            raise Recusado(403, "Acesso negado.")
        # O cabeçalho próprio obriga o navegador a bloquear pedidos vindos de outros sites.
        if api and self.headers.get("X-Hotel") != "1":
            raise Recusado(403, "Acesso negado.")

    def ler_json(self):
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            raise Recusado(415, "Formato inválido.")
        tamanho = int(self.headers.get("Content-Length") or 0)
        if tamanho > LIMITE_CORPO:
            raise Recusado(413, "Arquivo grande demais.")
        try:
            return json.loads(self.rfile.read(tamanho) or b"null")
        except ValueError:
            raise Recusado(400, "Dados inválidos.")

    def tratar(self, metodo):
        try:
            caminho = urlparse(self.path).path
            self.conferir_origem(caminho.startswith("/api/"))
            if metodo == "GET" and caminho in ARQUIVOS:
                arquivo, tipo = ARQUIVOS[caminho]
                with open(os.path.join(PASTA, arquivo), "rb") as f:
                    return self.responder(200, f.read(), tipo)
            corpo = self.ler_json() if metodo != "GET" else None
            c = conectar()
            try:
                with c:
                    resposta = self.rotear(c, metodo, caminho, corpo)
            finally:
                c.close()
            self.responder(200, resposta)
        except Recusado as e:
            self.responder(e.status, {"erro": e.mensagem})
        except Exception:
            traceback.print_exc()
            self.responder(500, {"erro": "Erro interno do sistema."})

    def rotear(self, c, metodo, caminho, corpo):
        partes = caminho.strip("/").split("/")
        if metodo == "GET" and caminho == "/api/estado":
            return estado(c)
        if metodo == "GET" and caminho == "/api/hospedes":
            qs = parse_qs(urlparse(self.path).query)
            cpf = digitos((qs.get("cpf") or [""])[0])
            if cpf:
                return buscar_por_cpf(c, cpf) if len(cpf) == 11 else {}
            return buscar_por_nome(c, (qs.get("q") or [""])[0])
        if metodo == "PUT" and partes[:2] == ["api", "quartos"] and len(partes) == 3:
            if not isinstance(corpo, dict):
                raise Recusado(400, "Dados inválidos.")
            salvar_quarto(c, numero_quarto(partes[2]), corpo)
            return {"ok": True}
        if metodo == "POST" and partes[:2] == ["api", "checkout"] and len(partes) == 3:
            # Guarda a estadia no histórico e libera o quarto numa única operação.
            n = numero_quarto(partes[2])
            if not isinstance(corpo, dict) or not isinstance(corpo.get("estadia"), dict) \
                    or not isinstance(corpo.get("quarto"), dict) or not corpo["estadia"].get("nome"):
                raise Recusado(400, "Dados inválidos.")
            novo_id = inserir_historico(c, n, corpo["estadia"])
            salvar_quarto(c, n, corpo["quarto"])
            return {"id": novo_id}
        if metodo == "DELETE" and caminho == "/api/historico":
            ids = corpo.get("ids") if isinstance(corpo, dict) else None
            if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
                raise Recusado(400, "Dados inválidos.")
            c.executemany("DELETE FROM historico WHERE id = ?", [(i,) for i in ids])
            return {"ok": True}
        if metodo == "POST" and caminho == "/api/importar":
            return importar(c, corpo)
        raise Recusado(404, "Não encontrado.")

    def do_GET(self):
        self.tratar("GET")

    def do_POST(self):
        self.tratar("POST")

    def do_PUT(self):
        self.tratar("PUT")

    def do_DELETE(self):
        self.tratar("DELETE")


class Servidor(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # no Windows, reutilizar a porta deixaria abrir o sistema duas vezes

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def main():
    criar_banco()
    abrir_navegador = not os.environ.get("HOTEL_SEM_NAVEGADOR")
    try:
        servidor = Servidor(("127.0.0.1", PORTA), Pedido)
    except OSError:
        print("O sistema do hotel já está aberto. Abrindo o navegador...")
        if abrir_navegador:
            webbrowser.open(ENDERECO)
        return
    threading.Thread(target=rotina_de_backup, daemon=True).start()
    print("=" * 60)
    print(" Sistema do hotel funcionando.")
    print(f" Endereço: {ENDERECO}")
    print(f" Dados:    {BANCO}")
    print(" NÃO FECHE ESTA JANELA enquanto estiver usando o sistema.")
    print("=" * 60)
    if abrir_navegador:
        webbrowser.open(ENDERECO)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        servidor.server_close()


if __name__ == "__main__":
    main()
