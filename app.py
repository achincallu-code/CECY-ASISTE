from flask import Flask, render_template, request, redirect, url_for, session, flash, send_file, abort, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from functools import wraps
from contextlib import closing
from pathlib import Path
from datetime import date, datetime, timedelta
from collections import Counter, defaultdict
from calendar import monthrange
from xml.sax.saxutils import escape
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import sqlite3, os, re, io, json, uuid, hashlib, hmac, secrets

import pdfplumber
from pdfminer.pdfdocument import PDFException
from pdfplumber.utils.exceptions import PdfminerException
from PIL import Image, UnidentifiedImageError
from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_CENTER
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, KeepTogether
from reportlab.lib.units import mm

ROOT = Path(__file__).resolve().parent
INSTANCE = ROOT / "instance"
UPLOADS = ROOT / "uploads"
INSTANCE.mkdir(exist_ok=True)
UPLOADS.mkdir(exist_ok=True)
DB_PATH = INSTANCE / "asistepro.db"
ALLOWED = {"pdf"}

try:
    import psycopg
except ImportError:
    psycopg = None

IS_PRODUCTION = os.environ.get("RENDER", "").lower() == "true" or \
    os.environ.get("FLASK_ENV", "").lower() == "production"
CONFIGURED_SECRET_KEY = os.environ.get("CECY_ASISTE_SECRET_KEY") or \
    os.environ.get("ASISTEPRO_SECRET_KEY")
if IS_PRODUCTION and not CONFIGURED_SECRET_KEY:
    raise RuntimeError("Configura CECY_ASISTE_SECRET_KEY antes de iniciar en producción.")

app = Flask(__name__)
app.config.update(
    SECRET_KEY=CONFIGURED_SECRET_KEY or "CAMBIAR-ESTA-CLAVE-ANTES-DE-PUBLICAR",
    MAX_CONTENT_LENGTH=15 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
)

STATUSES = ("Presente", "Falta", "Retardo", "Justificada")
STATUS_SYMBOLS = {"Presente":"•", "Falta":"F", "Retardo":"R", "Justificada":"J"}
HISTORY_STATUS_SYMBOLS = {"Presente":"●", "Falta":"F", "Retardo":"R", "Justificada":"J"}
JUSTIFICATION_STATUSES = ("Pendiente", "Aprobado", "Rechazado")
JUSTIFICATION_MAX_BYTES = 10 * 1024 * 1024
JUSTIFICATION_TYPES = {"pdf":"application/pdf", "jpg":"image/jpeg", "jpeg":"image/jpeg", "png":"image/png"}
DATABASE_ERRORS = (sqlite3.Error,) + ((psycopg.Error,) if psycopg else ())


class PostgreSQLRow:
    def __init__(self, columns, values):
        self._columns = tuple(columns)
        self._values = tuple(values)
        self._column_indexes = {name: index for index, name in enumerate(self._columns)}

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return self._values[self._column_indexes[key]]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def keys(self):
        return self._columns


def postgres_row_factory(cursor):
    columns = tuple(column.name for column in (cursor.description or ()))
    return lambda values: PostgreSQLRow(columns, values)


def adapt_postgres_sql(query):
    ignore_conflicts = bool(re.match(r"\s*INSERT\s+OR\s+IGNORE\s+INTO\b", query, re.I))
    if ignore_conflicts:
        query = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", query, count=1, flags=re.I)
    query = re.sub(r"\?", "%s", query)
    query = re.sub(r"\bCURRENT_TIMESTAMP\b", "CURRENT_TIMESTAMP::text", query, flags=re.I)
    if ignore_conflicts:
        query = query.rstrip().removesuffix(";").rstrip() + " ON CONFLICT DO NOTHING"
    return query


def adapt_postgres_schema(schema):
    schema = re.sub(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", "SERIAL PRIMARY KEY", schema, flags=re.I)
    return re.sub(r"\bBLOB\b", "BYTEA", schema, flags=re.I)


class PostgreSQLConnection:
    def __init__(self, connection):
        self._connection = connection

    def execute(self, query, parameters=()):
        return self._connection.execute(adapt_postgres_sql(query), tuple(parameters))

    def executescript(self, script):
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return self._connection.__exit__(exc_type, exc_value, traceback)

    def close(self):
        self._connection.close()

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()


def postgres_url():
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        if IS_PRODUCTION:
            raise RuntimeError("Configura DATABASE_URL con la conexión de Neon.")
        return None
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if not url.startswith("postgresql://"):
        raise RuntimeError("DATABASE_URL debe ser una URL de PostgreSQL de Neon.")
    if psycopg is None:
        raise RuntimeError("Falta psycopg; instala las dependencias de requirements.txt.")
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.setdefault("sslmode", "require")
    return urlunsplit(parts._replace(query=urlencode(query)))


def using_postgresql():
    return postgres_url() is not None


def connect():
    url = postgres_url()
    if url:
        return PostgreSQLConnection(psycopg.connect(url, row_factory=postgres_row_factory))
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def insert_id(con, query, parameters):
    if using_postgresql():
        return con.execute(query + " RETURNING id", parameters).fetchone()["id"]
    return con.execute(query, parameters).lastrowid


def init_db():
    with closing(connect()) as con, con:
        schema = """
        CREATE TABLE IF NOT EXISTS teachers(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS school_groups(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            teacher_id INTEGER NOT NULL REFERENCES teachers(id),
            code TEXT NOT NULL,
            career TEXT DEFAULT '',
            semester TEXT DEFAULT '',
            shift TEXT DEFAULT '',
            period TEXT DEFAULT '',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(teacher_id,code,career,semester,shift,period)
        );
        CREATE TABLE IF NOT EXISTS subjects(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL REFERENCES school_groups(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            teacher_label TEXT DEFAULT '',
            UNIQUE(group_id,name)
        );
        CREATE TABLE IF NOT EXISTS students(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL REFERENCES school_groups(id) ON DELETE CASCADE,
            control_number TEXT NOT NULL,
            list_number INTEGER DEFAULT 0,
            full_name TEXT NOT NULL,
            UNIQUE(group_id,control_number)
        );
        CREATE TABLE IF NOT EXISTS attendance(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
            student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
            day TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('Presente','Falta','Retardo','Justificada')),
            note TEXT DEFAULT '',
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(subject_id,student_id,day)
        );
        CREATE TABLE IF NOT EXISTS import_logs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            teacher_id INTEGER NOT NULL REFERENCES teachers(id),
            filename TEXT NOT NULL,
            groups_found INTEGER DEFAULT 0,
            students_found INTEGER DEFAULT 0,
            imported_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS change_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            teacher_id INTEGER NOT NULL REFERENCES teachers(id),
            subject_id INTEGER NOT NULL,
            student_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            previous_status TEXT,
            new_status TEXT NOT NULL,
            previous_note TEXT,
            new_note TEXT,
            changed_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS justifications(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            teacher_id INTEGER NOT NULL REFERENCES teachers(id),
            subject_id INTEGER NOT NULL REFERENCES subjects(id),
            student_id INTEGER NOT NULL REFERENCES students(id),
            day TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('Pendiente','Aprobado','Rechazado')),
            filename TEXT NOT NULL,
            content_type TEXT NOT NULL,
            document BLOB NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_by INTEGER NOT NULL REFERENCES teachers(id)
        );
        CREATE TABLE IF NOT EXISTS justification_changes(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            justification_id INTEGER NOT NULL REFERENCES justifications(id),
            teacher_id INTEGER NOT NULL REFERENCES teachers(id),
            previous_status TEXT,
            new_status TEXT NOT NULL,
            changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_attendance_day ON attendance(day);
        CREATE INDEX IF NOT EXISTS idx_students_group ON students(group_id);
        CREATE INDEX IF NOT EXISTS idx_justifications_attendance ON justifications(subject_id,student_id,day);
        """
        con.executescript(adapt_postgres_schema(schema) if using_postgresql() else schema)
        if using_postgresql():
            columns = {row["name"] for row in con.execute(
                """SELECT column_name AS name FROM information_schema.columns
                   WHERE table_schema=current_schema() AND table_name='change_log'"""
            )}
        else:
            columns = {row["name"] for row in con.execute("PRAGMA table_info(change_log)")}
        for column in ("previous_note", "new_note"):
            if column not in columns:
                con.execute(f"ALTER TABLE change_log ADD COLUMN {column} TEXT")
init_db()

def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("teacher_id"):
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapped

def teacher():
    if not session.get("teacher_id"):
        return None
    with closing(connect()) as con, con:
        return con.execute("SELECT * FROM teachers WHERE id=?", (session["teacher_id"],)).fetchone()

def owned_group(group_id):
    with connect() as con:
        return con.execute("SELECT * FROM school_groups WHERE id=? AND teacher_id=?",
                           (group_id, session["teacher_id"])).fetchone()

def owned_subject(subject_id):
    with closing(connect()) as con, con:
        return con.execute("""SELECT s.*,g.id AS group_id,g.code,g.career,g.semester,g.shift,g.period
            FROM subjects s JOIN school_groups g ON g.id=s.group_id
            WHERE s.id=? AND g.teacher_id=?""", (subject_id, session["teacher_id"])).fetchone()

@app.context_processor
def inject_globals():
    return {"current_teacher": teacher(), "today_iso": date.today().isoformat(), "csrf_token": csrf_token}

def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]

def require_csrf():
    expected=session.get("csrf_token", "")
    supplied=request.form.get("csrf_token", "")
    if not expected or not supplied.isascii() or not hmac.compare_digest(expected,supplied):
        abort(400, "La sesión del formulario no es válida. Recarga la página e inténtalo de nuevo.")

@app.route("/")
def home():
    with connect() as con:
        has_users = con.execute("SELECT COUNT(*) FROM teachers").fetchone()[0]
    if not has_users:
        return redirect(url_for("register"))
    return redirect(url_for("dashboard") if session.get("teacher_id") else url_for("login"))

@app.route("/registro", methods=["GET","POST"])
def register():
    with connect() as con:
        exists = con.execute("SELECT COUNT(*) FROM teachers").fetchone()[0]
    if exists:
        return redirect(url_for("login"))
    if request.method == "POST":
        name = request.form.get("full_name","").strip()
        email = request.form.get("email","").strip().lower()
        password = request.form.get("password","")
        if not name or not email or len(password) < 9:
            flash("Completa todos los campos. Usa una contraseña de al menos 9 caracteres.", "error")
        else:
            with connect() as con:
                con.execute("INSERT INTO teachers(full_name,email,password_hash) VALUES(?,?,?)",
                            (name,email,generate_password_hash(password)))
            flash("Cuenta creada. Inicia sesión para continuar.", "success")
            return redirect(url_for("login"))
    return render_template("auth.html", mode="register")

@app.route("/login", methods=["GET","POST"])
def login():
    with connect() as con:
        can_register = not con.execute("SELECT EXISTS(SELECT 1 FROM teachers)").fetchone()[0]
        user = None
        if request.method == "POST":
            email=request.form.get("email","").strip().lower()
            user=con.execute("SELECT * FROM teachers WHERE email=?",(email,)).fetchone()
    if request.method == "POST":
        password=request.form.get("password","")
        if user and check_password_hash(user["password_hash"],password):
            session.clear()
            session["teacher_id"]=user["id"]
            session["teacher_name"]=user["full_name"]
            return redirect(url_for("dashboard"))
        flash("No se pudo iniciar sesión. Revisa tus datos.", "error")
    return render_template("auth.html", mode="login", can_register=can_register)

@app.route("/salir")
@login_required
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/dashboard")
@login_required
def dashboard():
    with connect() as con:
        groups=con.execute("""SELECT g.*,COUNT(DISTINCT st.id) students_count,
            COUNT(DISTINCT su.id) subjects_count FROM school_groups g
            LEFT JOIN students st ON st.group_id=g.id LEFT JOIN subjects su ON su.group_id=g.id
            WHERE g.teacher_id=? GROUP BY g.id ORDER BY g.code""",(session["teacher_id"],)).fetchall()
        n_students=con.execute("""SELECT COUNT(*) FROM students st JOIN school_groups g ON g.id=st.group_id
            WHERE g.teacher_id=?""",(session["teacher_id"],)).fetchone()[0]
        today_count=con.execute("""SELECT COUNT(*) FROM attendance a JOIN subjects s ON s.id=a.subject_id
            JOIN school_groups g ON g.id=s.group_id WHERE g.teacher_id=? AND a.day=?""",
            (session["teacher_id"],date.today().isoformat())).fetchone()[0]
        recent=con.execute("""SELECT il.* FROM import_logs il WHERE teacher_id=? ORDER BY imported_at DESC LIMIT 4""",
                           (session["teacher_id"],)).fetchall()
    return render_template("dashboard.html",groups=groups,n_students=n_students,today_count=today_count,recent=recent)

@app.route("/importar",methods=["GET","POST"])
@login_required
def import_pdf():
    if request.method=="POST":
        f=request.files.get("pdf")
        if not f or not f.filename or not f.filename.lower().endswith(".pdf"):
            flash("Selecciona un archivo PDF.", "error")
            return redirect(url_for("import_pdf"))
        filename=f.filename.replace("\\", "/").rsplit("/",1)[-1]
        safe_filename=secure_filename(filename)
        if not safe_filename:
            flash("El nombre del archivo no es válido.", "error")
            return redirect(url_for("import_pdf"))
        token=uuid.uuid4().hex
        path=UPLOADS/f"{token}_{safe_filename}"
        try:
            f.save(path)
            parsed=parse_pdf(path)
            if not parsed["students"]:
                detail = " ".join(parsed["warnings"])
                raise ValueError(f"No se detectaron filas de alumnos. {detail or 'El formato no coincide con los patrones admitidos.'}")
            preview_path = INSTANCE / f"preview_{token}.json"
            preview_path.write_text(json.dumps({"token":token,"filename":filename,"data":parsed}, ensure_ascii=False),
                                    encoding="utf-8")
            cleanup_import_file(path)
            old_token = session.get("pending_import_token")
            if old_token:
                cleanup_pending_import(old_token)
            session["pending_import_token"] = token
            return redirect(url_for("preview_import"))
        except (OSError, ValueError, PDFException, PdfminerException) as e:
            app.logger.warning("No se pudo analizar el PDF", exc_info=True)
            cleanup_import_file(path)
            cleanup_import_file(INSTANCE / f"preview_{token}.json")
            flash(f"No se pudo analizar el PDF: {e}", "error")
            return redirect(url_for("import_pdf"))
    return render_template("import.html")

def cleanup_import_file(path):
    try:
        path.unlink(missing_ok=True)
    except OSError:
        app.logger.exception("No se pudo eliminar un archivo temporal de importación")
        flash("No se pudo eliminar un archivo temporal de importación; revisa el registro del servidor.", "error")

def cleanup_pending_import(token):
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        app.logger.error("Token de importación inválido")
        return
    preview_path = INSTANCE / f"preview_{token}.json"
    if preview_path.exists():
        try:
            pending = json.loads(preview_path.read_text(encoding="utf-8"))
            filename = secure_filename(pending["filename"])
        except (OSError, ValueError, KeyError, TypeError):
            app.logger.exception("No se pudo leer la importación temporal")
            flash("No se pudo limpiar la importación temporal; revisa el registro del servidor.", "error")
            return
        cleanup_import_file(UPLOADS / f"{token}_{filename}")
    cleanup_import_file(preview_path)

def extract_pdf_page_text(page):
    """Punto de integración para OCR local: por ahora solo extrae texto del PDF."""
    return page.extract_text() or ""

def extract_aligned_pdf_metadata(page, labels):
    words = sorted(page.extract_words(), key=lambda word: (word["top"], word["x0"]))
    rows = []
    for word in words:
        if not rows or abs(rows[-1][0] - word["top"]) > 2:
            rows.append((word["top"], [word]))
        else:
            rows[-1][1].append(word)

    metadata = {}
    label_word = re.compile(
        r"^(CARRERA|ASIGNATURA|MATERIA|PERIODO|PERÍODO|SEMESTRE|GRUPO|TURNO|PROFESOR):$",
        re.I,
    )
    for row_index, (top, row_words) in enumerate(rows):
        marked = []
        for word_index, word in enumerate(row_words):
            match = label_word.fullmatch(word["text"])
            if match and labels[match.group(1).upper()]:
                marked.append((word_index, word, labels[match.group(1).upper()]))
        if len(marked) < 2 or any(
            marked[index + 1][0] != marked[index][0] + 1
            for index in range(len(marked) - 1)
        ):
            continue

        value_row = next(
            (candidate for candidate in rows[row_index + 1:]
             if 0 < candidate[0] - top <= 25),
            None,
        )
        if value_row is None:
            continue

        values = {}
        for index, (_, label, field) in enumerate(marked):
            left = label["x0"] - 5
            right = marked[index + 1][1]["x0"] if index + 1 < len(marked) else float("inf")
            value = " ".join(
                word["text"] for word in value_row[1]
                if left <= word["x0"] < right
            ).strip()
            if value:
                values[field] = value
        if values:
            metadata.update(values)
    return metadata

def parse_pdf(path):
    """Extrae filas orientativas sin completar datos que no aparezcan en el documento."""
    result={"groups":[],"students":[],"warnings":[]}
    current={"career":"","subject":"","period":"","semester":"","group":"","shift":"","teacher":""}
    labels = {"CARRERA":"career", "ASIGNATURA":"subject", "MATERIA":"subject",
              "PERIODO":"period", "PERÍODO":"period", "SEMESTRE":"semester",
              "GRUPO":"group", "TURNO":"shift", "PROFESOR":"teacher", "PARCIAL":None}
    label_pattern = re.compile(r"(?<!\w)(CARRERA|ASIGNATURA|MATERIA|PERIODO|PERÍODO|SEMESTRE|GRUPO|TURNO|PROFESOR|PARCIAL)\s*:\s*", re.I)
    with pdfplumber.open(path) as pdf:
        for page_no,page in enumerate(pdf.pages,1):
            text=extract_pdf_page_text(page)
            if not text.strip():
                result["warnings"].append(f"Página {page_no}: no se pudo extraer texto. Si es una imagen escaneada, necesita OCR.")
                continue
            aligned_metadata = extract_aligned_pdf_metadata(page, labels)
            if "group" in aligned_metadata and aligned_metadata["group"] != current["group"]:
                current = {field: "" for field in current}
            current.update(aligned_metadata)
            page_start = len(result["students"])
            seen_metadata = set()
            for raw in text.splitlines():
                line=" ".join(raw.split())
                matches=list(label_pattern.finditer(line))
                if matches:
                    metadata_matches = [match for match in matches if labels[match.group(1).upper()]]
                    if len(metadata_matches) > 1 and all(
                        not line[metadata_matches[index].end():metadata_matches[index + 1].start()].strip()
                        for index in range(len(metadata_matches) - 1)
                    ):
                        continue
                    for index, match in enumerate(matches):
                        field=labels[match.group(1).upper()]
                        value=line[match.end():matches[index+1].start() if index+1<len(matches) else len(line)].strip()
                        if field == "group" and value != current["group"]:
                            for name in current:
                                if name != "group" and name not in seen_metadata:
                                    current[name] = ""
                        if field:
                            current[field]=value
                            if field == "group":
                                seen_metadata.clear()
                            else:
                                seen_metadata.add(field)
                    continue
                match=re.match(r"^(\d{1,3})[.)]?\s+(.+)$", line)
                if not match:
                    continue
                number, rest=match.groups()
                parts=rest.split(maxsplit=1)
                first=parts[0]
                has_control=bool(re.fullmatch(r"[A-Za-z0-9-]+", first) and re.search(r"\d", first))
                control=first if has_control else ""
                name=(parts[1] if len(parts)>1 else "") if has_control else rest
                if not has_control and not re.search(r"[^\W\d_]", name, re.UNICODE):
                    continue
                original_fields={**current, "list_number":number, "control_number":control,
                                 "full_name":name.strip()}
                result["students"].append({
                    **current, "list_number":number, "control_number":control,
                    "full_name":name.strip(), "page":page_no, "original":raw,
                    "original_fields":original_fields
                })
            if page.images and len(result["students"]) == page_start:
                result["warnings"].append(f"Página {page_no}: contiene imágenes y no se reconocieron filas. Si la lista está escaneada, necesita OCR.")
    update_import_groups(result)
    return result

IMPORT_FIELDS = ("group", "career", "semester", "shift", "period", "subject",
                 "teacher", "list_number", "control_number", "full_name")
GROUP_FIELDS = ("group", "career", "semester", "shift", "period")

def update_import_groups(data):
    groups={}
    for index,student in enumerate(data["students"]):
        key=tuple(student[field] for field in GROUP_FIELDS)
        normalized=tuple(value.strip().casefold() for value in key)
        group=groups.setdefault(normalized,{"key":key,"subjects":set(),"student_indexes":[],"students":set()})
        group["student_indexes"].append(index)
        control_number=student["control_number"].strip().casefold()
        group["students"].add(control_number if control_number else ("row",index))
        if student["subject"]:
            group["subjects"].add(student["subject"])
    data["groups"]=[{"code":g["key"][0],"career":g["key"][1],"semester":g["key"][2],
                     "shift":g["key"][3],"period":g["key"][4],"subjects":sorted(g["subjects"]),
                     "student_indexes":g["student_indexes"],"student_count":len(g["students"]),
                     "row_count":len(g["student_indexes"])}
                    for g in groups.values()]

def validate_import(data):
    seen={}
    for student in data["students"]:
        for field in IMPORT_FIELDS:
            student[field]=str(student.get(field, ""))
        errors=[]
        for field, label in (("group","grupo"),("control_number","matrícula"),("full_name","nombre")):
            if not student[field].strip():
                errors.append(f"Falta {label}.")
        if student["full_name"].strip() and not re.search(r"[^\W\d_]", student["full_name"], re.UNICODE):
            errors.append("El nombre debe contener letras.")
        number=student["list_number"].strip()
        if not number.isascii() or not number.isdigit() or not 1 <= int(number) <= 999:
            errors.append("El número de lista debe estar entre 1 y 999.")
        student["errors"]=errors
        student["duplicate"]=False
        if errors:
            continue
        key=tuple(student[field].strip().casefold() for field in GROUP_FIELDS) + (student["control_number"].strip().casefold(),)
        if key in seen:
            previous=seen[key]
            if (previous["full_name"].strip().casefold(), int(previous["list_number"])) != (student["full_name"].strip().casefold(), int(number)):
                errors.append("La misma matrícula tiene nombre o número de lista diferente en otra fila.")
            else:
                student["duplicate"]=True
        else:
            seen[key]=student
    return not any(student["errors"] for student in data["students"])

@app.route("/importar/vista-previa",methods=["GET","POST"])
@login_required
def preview_import():
    token = session.get("pending_import_token")
    if not token: return redirect(url_for("import_pdf"))
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        session.pop("pending_import_token", None)
        flash("La vista previa ya no está disponible.", "error")
        return redirect(url_for("import_pdf"))
    preview_path = INSTANCE / f"preview_{token}.json"
    if not preview_path.exists():
        session.pop("pending_import_token", None)
        flash("La vista previa ya no está disponible.", "error")
        return redirect(url_for("import_pdf"))
    try:
        pending = json.loads(preview_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        app.logger.exception("No se pudo leer la vista previa")
        flash("No se pudo leer la vista previa; vuelve a seleccionar el archivo.", "error")
        return redirect(url_for("import_pdf"))
    data=pending["data"]
    if request.method=="POST":
        if request.form.get("token") != token:
            flash("La vista previa cambió en otra pestaña. Revisa la importación actual.", "error")
            return redirect(url_for("preview_import"))
        if request.form.get("action") == "cancel":
            cleanup_pending_import(token)
            session.pop("pending_import_token",None)
            flash("Importación cancelada; no se guardaron alumnos.", "success")
            return redirect(url_for("import_pdf"))
        for index, student in enumerate(data["students"]):
            for field in IMPORT_FIELDS:
                student[field]=request.form.get(f"{field}_{index}", "").strip()
        update_import_groups(data)
        if not validate_import(data):
            flash("Corrige los registros incompletos o contradictorios antes de importar.", "error")
            return render_template("preview.html",data=data,filename=pending["filename"])
        try:
            with connect() as con:
                groups_map={}
                skipped=0
                for st in data["students"]:
                    gkey=tuple(st[field] for field in GROUP_FIELDS)
                    normalized=tuple(value.casefold() for value in gkey)
                    if normalized not in groups_map:
                        row=con.execute("""SELECT id FROM school_groups WHERE teacher_id=?
                            AND lower(trim(code))=lower(?) AND lower(trim(career))=lower(?)
                            AND lower(trim(semester))=lower(?) AND lower(trim(shift))=lower(?)
                            AND lower(trim(period))=lower(?)""",(session["teacher_id"],*gkey)).fetchone()
                        if row:
                            groups_map[normalized]=row["id"]
                        else:
                            groups_map[normalized]=insert_id(con, """INSERT INTO school_groups
                                (teacher_id,code,career,semester,shift,period) VALUES(?,?,?,?,?,?)""",
                                (session["teacher_id"],*gkey))
                    gid=groups_map[normalized]
                    if st["subject"]:
                        con.execute("INSERT OR IGNORE INTO subjects(group_id,name,teacher_label) VALUES(?,?,?)",
                                    (gid,st["subject"],st["teacher"]))
                    existing=con.execute("SELECT id FROM students WHERE group_id=? AND lower(trim(control_number))=lower(?)",
                                         (gid,st["control_number"])).fetchone()
                    if existing:
                        skipped+=1
                    else:
                        con.execute("INSERT INTO students(group_id,control_number,list_number,full_name) VALUES(?,?,?,?)",
                                    (gid,st["control_number"],int(st["list_number"]),st["full_name"]))
                con.execute("INSERT INTO import_logs(teacher_id,filename,groups_found,students_found) VALUES(?,?,?,?)",
                            (session["teacher_id"],pending["filename"],len(data["groups"]),len(data["students"])))
            session.pop("pending_import_token",None)
            cleanup_pending_import(token)
            flash(f"Importación completada: {len(data['groups'])} grupos, {len(data['students'])} filas y {skipped} alumnos ya registrados o repetidos conservados sin cambios.", "success")
            return redirect(url_for("dashboard"))
        except DATABASE_ERRORS as e:
            app.logger.exception("Error al guardar la importación")
            flash(f"Error al guardar la importación: {e}", "error")
    else:
        validate_import(data)
    return render_template("preview.html",data=data,filename=pending["filename"])

@app.route("/grupo/<int:group_id>")
@login_required
def group_detail(group_id):
    group=owned_group(group_id)
    if not group: abort(404)
    with connect() as con:
        subjects=con.execute("SELECT * FROM subjects WHERE group_id=? ORDER BY name",(group_id,)).fetchall()
        students=con.execute("SELECT * FROM students WHERE group_id=? ORDER BY list_number,full_name",(group_id,)).fetchall()
        count=con.execute("SELECT COUNT(*) FROM students WHERE group_id=?",(group_id,)).fetchone()[0]
    return render_template("group.html",group=group,subjects=subjects,students=students,count=count)

@app.route("/grupo/<int:group_id>/alumno/nuevo",methods=["POST"])
@login_required
def add_student(group_id):
    if not owned_group(group_id): abort(404)
    control=request.form.get("control_number","").strip()
    name=request.form.get("full_name","").strip()
    number=request.form.get("list_number","0").strip()
    if not control or not name:
        flash("La matrícula y el nombre son obligatorios.","error")
    else:
        with connect() as con:
            con.execute("INSERT OR IGNORE INTO students(group_id,control_number,list_number,full_name) VALUES(?,?,?,?)",
                        (group_id,control,int(number or 0),name))
        flash("Alumno agregado (si la matrícula ya existía, se conservó el registro).","success")
    return redirect(url_for("group_detail",group_id=group_id))

@app.route("/grupo/<int:group_id>/materia/nueva",methods=["POST"])
@login_required
def add_subject(group_id):
    if not owned_group(group_id): abort(404)
    name=request.form.get("name","").strip()
    if name:
        with connect() as con:
            con.execute("INSERT OR IGNORE INTO subjects(group_id,name) VALUES(?,?)",(group_id,name))
        flash("Materia agregada.","success")
    return redirect(url_for("group_detail",group_id=group_id))

@app.route("/asistencia/<int:subject_id>",methods=["GET","POST"])
@login_required
def attendance(subject_id):
    subject=owned_subject(subject_id)
    if not subject: abort(404)
    selected=request.form.get("day", "") if request.method=="POST" else request.args.get("day",date.today().isoformat())
    try:
        if date.fromisoformat(selected).isoformat() != selected:
            raise ValueError("Fecha no válida")
    except ValueError:
        flash("Selecciona una fecha de clase válida.", "error")
        return redirect(url_for("attendance",subject_id=subject_id))
    with connect() as con:
        students=con.execute("SELECT * FROM students WHERE group_id=? ORDER BY list_number,full_name",
                             (subject["group_id"],)).fetchall()
        records=con.execute("SELECT * FROM attendance WHERE subject_id=? AND day=?",
                            (subject_id,selected)).fetchall()
    record_map={r["student_id"]:{"status":r["status"],"note":r["note"] or ""} for r in records}
    for st in students:
        record_map.setdefault(st["id"],{"status":"Presente","note":""})
    if request.method=="POST":
        action=request.form.get("action")
        if action not in ("review","edit","confirm"):
            abort(400)
        invalid=False
        for st in students:
            status=request.form.get(f"status_{st['id']}")
            note=request.form.get(f"note_{st['id']}","").strip()
            if status not in STATUSES:
                invalid=True
            else:
                record_map[st["id"]]={"status":status,"note":note}
        if not students:
            flash("El grupo no tiene alumnos para registrar.", "error")
        elif invalid:
            flash("Revisa los estados: falta un alumno o hay un estado inválido. No se guardó la asistencia.", "error")
        elif action=="review":
            session["attendance_review"]=attendance_review_digest(subject_id,selected,students,record_map)
            counts=Counter(record_map[st["id"]]["status"] for st in students)
            return render_template("attendance_confirm.html",subject=subject,students=students,
                                   records=record_map,selected=selected,counts=counts)
        elif action=="confirm":
            expected=session.get("attendance_review", "")
            actual=attendance_review_digest(subject_id,selected,students,record_map)
            if not hmac.compare_digest(expected,actual):
                flash("La revisión cambió o ya no está disponible. Revisa nuevamente antes de guardar.", "error")
                counts=Counter(record_map[st["id"]]["status"] for st in students)
                return render_template("attendance.html",subject=subject,students=students,records=record_map,
                                       selected=selected,counts=counts,statuses=STATUSES,unsaved=True)
            try:
                with connect() as con:
                    for st in students:
                        record=record_map[st["id"]]
                        old=con.execute("SELECT status,note FROM attendance WHERE subject_id=? AND student_id=? AND day=?",
                                        (subject_id,st["id"],selected)).fetchone()
                        previous_note=(old["note"] or "") if old else None
                        if old and old["status"]==record["status"] and previous_note==record["note"]:
                            continue
                        con.execute("""INSERT INTO attendance(subject_id,student_id,day,status,note) VALUES(?,?,?,?,?)
                            ON CONFLICT(subject_id,student_id,day) DO UPDATE SET status=excluded.status,note=excluded.note,
                            updated_at=CURRENT_TIMESTAMP""",(subject_id,st["id"],selected,record["status"],record["note"]))
                        con.execute("""INSERT INTO change_log
                            (teacher_id,subject_id,student_id,day,previous_status,new_status,previous_note,new_note)
                            VALUES(?,?,?,?,?,?,?,?)""",(session["teacher_id"],subject_id,st["id"],selected,
                            old["status"] if old else None,record["status"],previous_note,record["note"]))
                session.pop("attendance_review",None)
                flash(f"Asistencia guardada: grupo {subject['code']}, {subject['name']}, fecha {selected}.","success")
                return redirect(url_for("attendance",subject_id=subject_id,day=selected))
            except DATABASE_ERRORS:
                app.logger.exception("No se pudo guardar la asistencia")
                flash("No se pudo guardar la asistencia; inténtalo de nuevo.", "error")
    counts=Counter(record_map[st["id"]]["status"] for st in students)
    return render_template("attendance.html",subject=subject,students=students,records=record_map,
                           selected=selected,counts=counts,statuses=STATUSES,unsaved=request.method=="POST")

def attendance_review_digest(subject_id, selected, students, records):
    values=[session["teacher_id"],subject_id,selected,
            [[st["id"],records[st["id"]]["status"],records[st["id"]]["note"]] for st in students]]
    return hashlib.sha256(json.dumps(values,ensure_ascii=False).encode("utf-8")).hexdigest()

def validate_justification_file(upload):
    if not upload or not upload.filename:
        raise ValueError("Selecciona un comprobante PDF, JPG o PNG.")
    filename=secure_filename(upload.filename.replace("\\","/").rsplit("/",1)[-1])
    extension=filename.rsplit(".",1)[-1].lower() if "." in filename else ""
    if not filename or len(filename)>200 or extension not in JUSTIFICATION_TYPES:
        raise ValueError("El archivo debe ser PDF, JPG o PNG y tener un nombre válido.")
    try:
        content=upload.stream.read(JUSTIFICATION_MAX_BYTES+1)
    except OSError as exc:
        raise ValueError("No se pudo leer el comprobante.") from exc
    if len(content)>JUSTIFICATION_MAX_BYTES:
        raise ValueError("El comprobante supera el límite de 10 MB.")
    if not content:
        raise ValueError("El comprobante está vacío.")
    try:
        if extension=="pdf":
            if not content.startswith(b"%PDF-"):
                raise ValueError("El contenido no coincide con un PDF.")
            with pdfplumber.open(io.BytesIO(content)) as pdf:
                if not pdf.pages:
                    raise ValueError("El PDF no contiene páginas.")
        else:
            with Image.open(io.BytesIO(content)) as image:
                if image.format != ("PNG" if extension=="png" else "JPEG"):
                    raise ValueError("El contenido no coincide con la extensión de imagen.")
                image.verify()
    except (PdfminerException, PDFException, UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("El comprobante está dañado o no es un archivo válido.") from exc
    return filename,JUSTIFICATION_TYPES[extension],content

@app.route("/justificantes")
@login_required
def justifications():
    with closing(connect()) as con, con:
        items=con.execute("""SELECT j.id,j.subject_id,j.day,j.status,j.filename,j.created_at,j.updated_at,
            st.full_name AS student_name,st.control_number,s.name AS subject_name,g.code AS group_code,
            t.full_name AS updated_by_name
            FROM justifications j JOIN students st ON st.id=j.student_id
            JOIN subjects s ON s.id=j.subject_id JOIN school_groups g ON g.id=s.group_id
            JOIN teachers t ON t.id=j.updated_by
            WHERE j.teacher_id=? AND g.teacher_id=? ORDER BY j.created_at DESC,j.id DESC""",
            (session["teacher_id"],session["teacher_id"])).fetchall()
        changes=con.execute("""SELECT c.justification_id,c.previous_status,c.new_status,c.changed_at,
            t.full_name AS teacher_name FROM justification_changes c
            JOIN justifications j ON j.id=c.justification_id
            JOIN subjects s ON s.id=j.subject_id JOIN school_groups g ON g.id=s.group_id
            JOIN teachers t ON t.id=c.teacher_id
            WHERE j.teacher_id=? AND g.teacher_id=? ORDER BY c.changed_at DESC,c.id DESC""",
            (session["teacher_id"],session["teacher_id"])).fetchall()
    changes_by_id=defaultdict(list)
    for change in changes:
        changes_by_id[change["justification_id"]].append(change)
    return render_template("justifications.html",items=items,changes_by_id=changes_by_id,
                           statuses=JUSTIFICATION_STATUSES)

@app.route("/justificantes/nuevo",methods=["GET","POST"])
@login_required
def new_justification():
    if request.method=="POST":
        require_csrf()
    selected=(request.form if request.method=="POST" else request.args).get("subject_id",type=int)
    with closing(connect()) as con, con:
        subjects=con.execute("""SELECT s.id,s.name,g.code FROM subjects s JOIN school_groups g ON g.id=s.group_id
            WHERE g.teacher_id=? ORDER BY g.code,s.name""",(session["teacher_id"],)).fetchall()
    subject=owned_subject(selected) if selected else None
    if selected and not subject:
        abort(404)
    students=[]
    if subject:
        with closing(connect()) as con, con:
            students=con.execute("SELECT id,full_name,control_number FROM students WHERE group_id=? ORDER BY list_number,full_name",
                                 (subject["group_id"],)).fetchall()
    if request.method=="POST":
        if not subject:
            abort(400, "Selecciona una materia válida.")
        student_id=request.form.get("student_id",type=int)
        day=request.form.get("day","")
        try:
            if not any(student["id"]==student_id for student in students):
                raise ValueError("Selecciona un alumno de este grupo.")
            try:
                valid_day=date.fromisoformat(day).isoformat()==day
            except ValueError:
                valid_day=False
            if not valid_day:
                raise ValueError("Selecciona una fecha válida.")
            filename,content_type,content=validate_justification_file(request.files.get("document"))
        except ValueError as exc:
            flash(f"No se pudo registrar el justificante: {exc}", "error")
            return render_template("justification_new.html",subjects=subjects,subject=subject,students=students,
                                   selected_student=student_id,selected_day=day),400
        try:
            with closing(connect()) as con, con:
                justification_id=insert_id(con, """INSERT INTO justifications
                    (teacher_id,subject_id,student_id,day,status,filename,content_type,document,updated_by)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                    (session["teacher_id"],selected,student_id,day,"Pendiente",filename,content_type,content,session["teacher_id"]))
                con.execute("""INSERT INTO justification_changes(justification_id,teacher_id,previous_status,new_status)
                    VALUES(?,?,?,?)""",(justification_id,session["teacher_id"],None,"Pendiente"))
        except DATABASE_ERRORS:
            app.logger.exception("No se pudo guardar el justificante")
            flash("No se pudo guardar el justificante. Inténtalo de nuevo.", "error")
            return render_template("justification_new.html",subjects=subjects,subject=subject,students=students,
                                   selected_student=student_id,selected_day=day),500
        flash("Justificante registrado como pendiente. La asistencia no se modificó.", "success")
        return redirect(url_for("justifications"))
    return render_template("justification_new.html",subjects=subjects,subject=subject,students=students)

def owned_justification(justification_id, include_document=False):
    columns="j.*" if include_document else "j.id,j.status"
    with closing(connect()) as con, con:
        return con.execute(f"""SELECT {columns} FROM justifications j
            JOIN subjects s ON s.id=j.subject_id JOIN school_groups g ON g.id=s.group_id
            WHERE j.id=? AND j.teacher_id=? AND g.teacher_id=?""",
            (justification_id,session["teacher_id"],session["teacher_id"])).fetchone()

@app.route("/justificantes/<int:justification_id>/archivo")
@login_required
def justification_file(justification_id):
    item=owned_justification(justification_id,include_document=True)
    if not item: abort(404)
    response=send_file(io.BytesIO(item["document"]),mimetype=item["content_type"],
                       as_attachment=True,download_name=item["filename"])
    response.headers["X-Content-Type-Options"]="nosniff"
    response.headers["Cache-Control"]="private, no-store"
    return response

@app.route("/justificantes/<int:justification_id>/estado",methods=["POST"])
@login_required
def update_justification_status(justification_id):
    require_csrf()
    status=request.form.get("status","")
    if status not in JUSTIFICATION_STATUSES:
        abort(400, "Estado de justificante no válido.")
    try:
        with closing(connect()) as con, con:
            if not using_postgresql():
                con.execute("BEGIN IMMEDIATE")
            query="""SELECT j.status FROM justifications j JOIN subjects s ON s.id=j.subject_id
                JOIN school_groups g ON g.id=s.group_id WHERE j.id=? AND j.teacher_id=? AND g.teacher_id=?"""
            if using_postgresql():
                query += " FOR UPDATE OF j"
            item=con.execute(query,(justification_id,session["teacher_id"],session["teacher_id"])).fetchone()
            if not item: abort(404)
            if item["status"]!=status:
                con.execute("""UPDATE justifications SET status=?,updated_by=?,updated_at=CURRENT_TIMESTAMP
                    WHERE id=?""",(status,session["teacher_id"],justification_id))
                con.execute("""INSERT INTO justification_changes(justification_id,teacher_id,previous_status,new_status)
                    VALUES(?,?,?,?)""",(justification_id,session["teacher_id"],item["status"],status))
    except DATABASE_ERRORS:
        app.logger.exception("No se pudo actualizar el justificante")
        flash("No se pudo actualizar el justificante. Inténtalo de nuevo.", "error")
        return redirect(url_for("justifications"))
    flash("Estado del justificante actualizado. La asistencia no se modificó.", "success")
    return redirect(url_for("justifications",_anchor=f"just-{justification_id}"))

@app.route("/historial/<int:subject_id>")
@login_required
def history(subject_id):
    subject=owned_subject(subject_id)
    if not subject: abort(404)
    start=request.args.get("desde","")
    end=request.args.get("hasta","")
    try:
        validate_date_range(start,end)
    except ValueError as exc:
        flash(str(exc), "error")
        return render_template("history.html",subject=subject,start=start,end=end,filter_error=True)
    sql="""SELECT a.day,a.status,a.note,st.id AS student_id,st.full_name,st.control_number FROM attendance a
        JOIN students st ON st.id=a.student_id WHERE a.subject_id=?"""
    params=[subject_id]
    if start: sql+=" AND a.day>=?"; params.append(start)
    if end: sql+=" AND a.day<=?"; params.append(end)
    sql+=" ORDER BY a.day DESC,st.list_number"
    changes_sql="""SELECT c.*, st.full_name, st.control_number, t.full_name AS teacher_name
        FROM change_log c JOIN students st ON st.id=c.student_id
        JOIN teachers t ON t.id=c.teacher_id WHERE c.subject_id=? AND c.teacher_id=?"""
    changes_params=[subject_id,session["teacher_id"]]
    if start: changes_sql+=" AND c.day>=?"; changes_params.append(start)
    if end: changes_sql+=" AND c.day<=?"; changes_params.append(end)
    changes_sql+=" ORDER BY c.changed_at DESC,c.id DESC"
    with closing(connect()) as con, con:
        rows=con.execute(sql,params).fetchall()
        students=con.execute("""SELECT id,list_number,full_name,control_number FROM students
            WHERE group_id=? ORDER BY list_number,full_name""",(subject["group_id"],)).fetchall()
        changes=con.execute(changes_sql,changes_params).fetchall()
        justification_rows=con.execute("""SELECT id,student_id,day,status FROM justifications
            WHERE subject_id=? AND teacher_id=? ORDER BY created_at DESC,id DESC""",
            (subject_id,session["teacher_id"])).fetchall()
    dates=sorted({row["day"] for row in rows})
    attendance_by_student=defaultdict(dict)
    for row in rows:
        attendance_by_student[row["student_id"]][row["day"]]=row
    justifications_by_attendance=defaultdict(list)
    for item in justification_rows:
        justifications_by_attendance[(item["student_id"],item["day"])].append(item)
    return render_template("history.html",subject=subject,students=students,dates=dates,
                           attendance_by_student=attendance_by_student,
                           history_status_symbols=HISTORY_STATUS_SYMBOLS,changes=changes,
                           start=start,end=end,justifications_by_attendance=justifications_by_attendance)

@app.route("/imprimir/<int:subject_id>")
@login_required
def print_pdf(subject_id):
    subject=owned_subject(subject_id)
    if not subject: abort(404)
    fmt=request.args.get("formato","moderno")
    formats={"lista":"lista","detallado":"detallado","cecytem":"lista","moderno":"detallado"}
    if fmt not in formats:
        abort(400, "Selecciona un diseño de reporte válido.")
    try:
        start,end=report_dates(request.args)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("report_options",subject_id=subject_id,**{
            key:request.args.get(key,"") for key in ("formato","filtro","fecha","desde","hasta")}))
    with closing(connect()) as con, con:
        students=con.execute("SELECT * FROM students WHERE group_id=? ORDER BY list_number,full_name",
                             (subject["group_id"],)).fetchall()
        sql="SELECT * FROM attendance WHERE subject_id=?"; params=[subject_id]
        if start: sql+=" AND day>=?"; params.append(start)
        if end: sql+=" AND day<=?"; params.append(end)
        records=con.execute(sql+" ORDER BY day,student_id",params).fetchall()
    output=make_report(subject,students,records,formats[fmt],start,end,teacher()["full_name"])
    group_name=secure_filename(subject["code"]) or "grupo"
    response=send_file(output,as_attachment=True,download_name=f"CECY_ASISTE_{formats[fmt]}_{group_name}.pdf",
                       mimetype="application/pdf")
    response.headers["Cache-Control"]="private, no-store"
    response.headers["X-Content-Type-Options"]="nosniff"
    return response

@app.route("/reportes/<int:subject_id>")
@login_required
def report_options(subject_id):
    subject=owned_subject(subject_id)
    if not subject: abort(404)
    start=request.args.get("desde","")
    end=request.args.get("hasta","")
    selected_filter=request.args.get("filtro") or ("periodo" if start or end else "todos")
    selected_format=request.args.get("formato") or "lista"
    reference=request.args.get("fecha") or date.today().isoformat()
    return render_template("report_options.html",subject=subject,start=start,end=end,
                           selected_filter=selected_filter,selected_format=selected_format,reference=reference)

def report_dates(args):
    mode=args.get("filtro")
    if mode not in (None,"todos","dia","semana","mes","periodo"):
        raise ValueError("Selecciona un filtro de fechas válido.")
    if mode=="todos":
        return "",""
    if mode in ("dia","semana","mes"):
        value=args.get("fecha","")
        if not value:
            raise ValueError("Selecciona una fecha de referencia.")
        validate_date_range(value,value)
        anchor=date.fromisoformat(value)
        if mode=="dia": return anchor.isoformat(),anchor.isoformat()
        if mode=="semana":
            try:
                first=anchor-timedelta(days=anchor.weekday())
                last=first+timedelta(days=6)
            except OverflowError:
                raise ValueError("La semana seleccionada está fuera del rango de fechas admitido.") from None
            return first.isoformat(),last.isoformat()
        return anchor.replace(day=1).isoformat(),anchor.replace(day=monthrange(anchor.year,anchor.month)[1]).isoformat()
    start=args.get("desde","")
    end=args.get("hasta","")
    if mode=="periodo" and not (start or end):
        raise ValueError("Indica al menos una fecha de inicio o fin del periodo.")
    validate_date_range(start,end)
    return start,end

def validate_date_range(start,end):
    for value in (start,end):
        if value:
            try:
                if date.fromisoformat(value).isoformat()!=value: raise ValueError
            except ValueError:
                raise ValueError("Selecciona fechas válidas.") from None
    if start and end and start>end:
        raise ValueError("La fecha inicial no puede ser posterior a la fecha final.")

def make_report(subject,students,records,fmt,start,end,teacher_name):
    buff=io.BytesIO()
    dates=sorted({r["day"] for r in records})
    date_width=12.5*mm
    fixed_matrix_width=(10+26+62+8*4+17)*mm
    matrix_page_width=fixed_matrix_width+len(dates)*date_width+24*mm
    page_width=max(landscape(letter)[0],matrix_page_width)
    page_size=(page_width,landscape(letter)[1])
    doc=SimpleDocTemplate(buff,pagesize=page_size,leftMargin=12*mm,rightMargin=12*mm,
                          topMargin=12*mm,bottomMargin=15*mm)
    styles=getSampleStyleSheet()
    blue=colors.HexColor("#17365D")
    title=ParagraphStyle("report-title",parent=styles["Title"],fontName="Helvetica-Bold",
                         fontSize=15,leading=18,alignment=TA_CENTER,textColor=blue)
    body=ParagraphStyle("report-body",parent=styles["Normal"],fontSize=9,leading=12)
    table_text=ParagraphStyle("report-cell",parent=body,fontSize=8.5,leading=10)
    table_heading=ParagraphStyle("report-heading",parent=table_text,fontName="Helvetica-Bold",
                                 textColor=colors.white,alignment=TA_CENTER)
    section=ParagraphStyle("report-section",parent=body,fontName="Helvetica-Bold",fontSize=10.5,leading=14,textColor=blue)
    def paragraph(value,style=table_text):
        return Paragraph(escape(str(value if value is not None else "")),style)
    def pct(count,total):
        return f"{100*count/total:.1f}%" if total else "Sin registros"
    def make_table(data,widths):
        table=Table(data,colWidths=widths,repeatRows=1,splitInRow=1,hAlign="LEFT")
        table.setStyle(TableStyle([
            ("BACKGROUND",(0,0),(-1,0),blue),("TEXTCOLOR",(0,0),(-1,0),colors.white),
            ("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),("FONTSIZE",(0,0),(-1,-1),8.5),
            ("GRID",(0,0),(-1,-1),.3,colors.HexColor("#CBD5E1")),
            ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#F3F6FA")]),
            ("VALIGN",(0,0),(-1,-1),"TOP"),("TOPPADDING",(0,0),(-1,-1),4),
            ("BOTTOMPADDING",(0,0),(-1,-1),4),("LEFTPADDING",(0,0),(-1,-1),4),
            ("RIGHTPADDING",(0,0),(-1,-1),4)
        ]))
        return table
    if start and end: period=f"{start} al {end}" if start!=end else start
    elif start: period=f"Desde {start} (sin fecha final)"
    elif end: period=f"Hasta {end} (sin fecha inicial)"
    else: period="Todos los registros"
    report_title="Lista de asistencia" if fmt=="lista" else "Reporte detallado de asistencia"
    story=[Paragraph("CECY_ASISTE",title),Paragraph(report_title,title),Spacer(1,4*mm)]
    meta=Table([
        [paragraph(f"Docente: {teacher_name}",body),paragraph(f"Grupo: {subject['code']}",body)],
        [paragraph(f"Materia: {subject['name']}",body),paragraph(f"Fecha o periodo: {period}",body)]
    ],colWidths=[(doc.width-12)/2,(doc.width-12)/2])
    meta.setStyle(TableStyle([("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),0),
                              ("RIGHTPADDING",(0,0),(-1,-1),8),("BOTTOMPADDING",(0,0),(-1,-1),4)]))
    story += [meta,Spacer(1,3*mm)]
    by_student=defaultdict(dict)
    for r in records: by_student[r["student_id"]][r["day"]]=r["status"]
    totals=Counter(r["status"] for r in records)
    total=len(records)
    summary=f"Registros: {total}  |  Presentes: {totals['Presente']}  |  Faltas: {totals['Falta']}  |  Retardos: {totals['Retardo']}  |  Justificadas: {totals['Justificada']}"
    story += [paragraph(summary,body),paragraph(f"Asistencia: {pct(totals['Presente'],total)}. Porcentaje = presentes / registros guardados.",body),Spacer(1,4*mm)]
    student_counts={}
    for st in students:
        student_counts[st["id"]]=Counter(by_student[st["id"]].values())
    headings=[paragraph(h,table_heading) for h in ("No.","Matrícula","Alumno")]
    headings += [Paragraph(f"{escape(day[8:10])}/{escape(day[5:7])}<br/>{escape(day[:4])}",table_heading) for day in dates]
    headings += [paragraph(h,table_heading) for h in ("P","F","R","J","% P")]
    data=[headings]
    for st in students:
        cnt=student_counts[st["id"]]
        row=[paragraph(st["list_number"]),paragraph(st["control_number"]),paragraph(st["full_name"])]
        row += [paragraph(STATUS_SYMBOLS.get(by_student[st["id"]].get(day),"—")) for day in dates]
        row += [paragraph(cnt[status]) for status in STATUSES]
        row.append(paragraph(pct(cnt["Presente"],sum(cnt.values()))))
        data.append(row)
    if not students:
        data.append([paragraph("Sin alumnos")] + [""]*(len(headings)-1))
    widths=[10*mm,26*mm,62*mm]+[date_width]*len(dates)+[8*mm]*4+[17*mm]
    if fmt=="lista":
        story.append(paragraph("Una sola lista · cada columna corresponde a un día registrado",section))
        story += [make_table(data,widths),Spacer(1,4*mm)]
        story.append(paragraph("• = Presente · F = Falta · R = Retardo · J = Justificada · — = Sin registro · % P = porcentaje presente",body))
    else:
        story.append(paragraph("Resumen del grupo",section))
        summary_data=[[paragraph(h,table_heading) for h in ("Estado","Registros","% de registros")]]
        for status in STATUSES:
            summary_data.append([paragraph(status),paragraph(totals[status]),paragraph(pct(totals[status],total))])
        story += [make_table(summary_data,[85*mm,70*mm,80*mm]),Spacer(1,4*mm),
                  paragraph("Asistencia por alumno y día",section),
                  make_table(data,widths),Spacer(1,4*mm),
                  paragraph("• = Presente · F = Falta · R = Retardo · J = Justificada · — = Sin registro · % P = porcentaje presente",body)]
    story.append(KeepTogether([Spacer(1,8*mm),paragraph(f"Firma del docente: _____________________________________   {teacher_name}",body)]))
    def footer(canvas,document):
        canvas.setFont("Helvetica",8.5)
        canvas.setFillColor(colors.HexColor("#64748B"))
        canvas.drawRightString(document.pagesize[0]-12*mm,8*mm,f"CECY_ASISTE · Página {document.page}")
    doc.build(story,onFirstPage=footer,onLaterPages=footer)
    buff.seek(0)
    return buff

@app.route("/ajustes")
@login_required
def settings():
    with connect() as con:
        logs=con.execute("SELECT * FROM import_logs WHERE teacher_id=? ORDER BY imported_at DESC, id DESC",
                         (session["teacher_id"],)).fetchall()
    return render_template("settings.html",logs=logs)


@app.route("/health")
def health():
    try:
        with closing(connect()) as con, con:
            con.execute("SELECT 1")
    except DATABASE_ERRORS:
        app.logger.exception("La comprobación de base de datos falló")
        return jsonify(status="unhealthy"), 503
    return jsonify(status="ok"), 200


@app.errorhandler(413)
def too_large(_):
    if request.path.startswith("/justificantes"):
        flash("El comprobante supera el límite de 10 MB.","error")
        return redirect(url_for("new_justification"))
    flash("El PDF supera el límite de 15 MB.","error")
    return redirect(url_for("import_pdf"))

if __name__=="__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "").lower() == "true")
