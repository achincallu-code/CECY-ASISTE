import gc
import sqlite3
import tempfile
import unittest
from pathlib import Path

from werkzeug.security import generate_password_hash

import app as module


class AttendanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = module.DB_PATH
        module.DB_PATH = Path(self.temp.name) / "test.db"
        module.init_db()
        module.app.config["TESTING"] = True
        self.client = module.app.test_client()
        with module.connect() as con:
            con.execute("INSERT INTO teachers(full_name,email,password_hash) VALUES(?,?,?)",
                        ("Docente", "teacher@example.invalid", generate_password_hash("password123")))
            con.execute("INSERT INTO teachers(full_name,email,password_hash) VALUES(?,?,?)",
                        ("Otro", "other@example.invalid", generate_password_hash("password123")))
            con.execute("INSERT INTO school_groups(teacher_id,code) VALUES(1,'A1')")
            con.execute("INSERT INTO subjects(group_id,name) VALUES(1,'Matematicas')")
            con.execute("INSERT INTO students(group_id,control_number,list_number,full_name) VALUES(1,'123',1,'Ana Perez')")
            con.execute("INSERT INTO students(group_id,control_number,list_number,full_name) VALUES(1,'456',2,'Luis Lopez')")
        con.close()
        self.login()

    def tearDown(self):
        module.DB_PATH = self.old_db
        gc.collect()
        self.temp.cleanup()

    def login(self):
        return self.client.post("/login", data={"email":"teacher@example.invalid", "password":"password123"})

    def form(self, action="review", first="Presente", second="Presente", note=""):
        return {"action":action,"day":"2026-03-04",
                "status_1":first,"note_1":note,"status_2":second,"note_2":""}

    def count(self, table):
        with module.connect() as con:
            value = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        con.close()
        return value

    def save(self, first="Presente", second="Presente", note=""):
        self.client.post("/asistencia/1", data=self.form("review", first, second, note))
        return self.client.post("/asistencia/1", data=self.form("confirm", first, second, note))

    def test_defaults_to_present_and_requires_confirmation(self):
        response = self.client.get("/asistencia/1?day=2026-03-04")
        self.assertEqual(response.data.count(b'value="Presente" selected'), 2)
        self.assertIn(b'id="count-present">2', response.data)
        response = self.client.post("/asistencia/1", data=self.form(second="Falta"))
        self.assertIn(b"Confirmar y guardar", response.data)
        self.assertEqual(self.count("attendance"), 0)
        response = self.client.post("/asistencia/1", data=self.form("edit", second="Falta"))
        self.assertIn(b'value="Falta" selected', response.data)
        self.assertIn(b'data-unsaved="true"', response.data)
        self.assertEqual(self.count("attendance"), 0)
        response = self.client.post("/asistencia/1", data=self.form("confirm"))
        self.assertIn("Revisa nuevamente".encode(), response.data)
        self.assertEqual(self.count("attendance"), 0)

    def test_persistence_logout_edit_and_change_history(self):
        saved = self.save(second="Falta", note="Primera")
        saved_page = self.client.get(saved.location)
        self.assertIn(b"Asistencia guardada: grupo A1, Matematicas, fecha 2026-03-04.", saved_page.data)
        self.client.get("/salir")
        self.login()
        response = self.client.get("/asistencia/1?day=2026-03-04")
        self.assertIn(b'value="Falta" selected', response.data)
        self.assertIn(b'value="Primera"', response.data)
        self.save(first="Retardo", second="Falta", note="Corregida")
        self.save(first="Retardo", second="Falta", note="Nueva nota")
        self.save(first="Retardo", second="Falta", note="Nueva nota")
        self.assertEqual(self.count("attendance"), 2)
        self.assertEqual(self.count("change_log"), 4)
        with module.connect() as con:
            row = con.execute("SELECT status,note FROM attendance WHERE student_id=1").fetchone()
            last = con.execute("SELECT previous_status,new_status,previous_note,new_note FROM change_log ORDER BY id DESC LIMIT 1").fetchone()
        con.close()
        self.assertEqual(tuple(row), ("Retardo", "Nueva nota"))
        self.assertEqual(tuple(last), ("Retardo", "Retardo", "Corregida", "Nueva nota"))
        history = self.client.get("/historial/1?desde=2026-03-04&hasta=2026-03-04")
        self.assertIn(b"Historial de modificaciones", history.data)
        self.assertIn(b"Nueva nota", history.data)
        self.assertIn(b"/asistencia/1?day=2026-03-04", history.data)
        self.assertNotIn(b"Nueva nota", self.client.get("/historial/1?desde=2026-04-01").data)
        self.client.get("/salir")
        self.client.post("/login", data={"email":"other@example.invalid","password":"password123"})
        self.assertEqual(self.client.get("/historial/1").status_code, 404)

    def test_history_rejects_invalid_date_ranges(self):
        self.save(second="Falta")
        for query,message in (
            ("desde=2026-02-31", "Selecciona fechas válidas."),
            ("desde=2026-04-01&hasta=2026-03-01", "La fecha inicial no puede ser posterior"),
        ):
            with self.subTest(query=query):
                response = self.client.get("/historial/1?" + query)
                self.assertIn(message.encode(), response.data)
                self.assertNotIn(b"Configurar reporte PDF", response.data)
                self.assertNotIn(b"Ana Perez", response.data)
        response = self.client.get("/historial/1?desde=2026-03-04")
        self.assertIn(b"Ana Perez", response.data)
        response = self.client.get("/historial/1?hasta=2026-03-03")
        self.assertIn(b"No hay registros para ese periodo", response.data)
        self.assertIn(b"registra una asistencia", response.data)

    def test_history_matrix_shows_compact_statuses_by_student_and_day(self):
        with module.connect() as con:
            con.executemany("INSERT INTO attendance(subject_id,student_id,day,status) VALUES(1,?,?,?)", [
                (1, "2026-03-04", "Presente"),
                (2, "2026-03-04", "Falta"),
                (1, "2026-03-05", "Retardo"),
                (2, "2026-03-06", "Justificada"),
            ])
        con.close()

        response = self.client.get("/historial/1")
        attendance_page = self.client.get("/asistencia/1")

        self.assertIn(b'class="history-matrix-table"', response.data)
        self.assertIn(b"Todas las asistencias", attendance_page.data)
        self.assertIn(b"Todos los d\xc3\xadas en una sola lista.", response.data)
        self.assertIn(b'<details class="history-log-details">', response.data)
        self.assertIn(b"Lista compacta PDF", response.data)
        self.assertIn(b"Reporte detallado PDF", response.data)
        self.assertLess(response.data.index(b"Lista compacta PDF"), response.data.index(b'class="history-matrix-table"'))
        self.assertIn(b'Editar asistencia del 2026-03-04', response.data)
        self.assertIn(b'Editar asistencia del 2026-03-05', response.data)
        self.assertIn(b'Editar asistencia del 2026-03-06', response.data)
        self.assertIn("●".encode(), response.data)
        self.assertIn(b">F</span>", response.data)
        self.assertIn(b">R</span>", response.data)
        self.assertIn(b">J</span>", response.data)
        self.assertIn(b"Sin registro guardado", response.data)

    def test_invalid_or_incomplete_submission_is_not_saved(self):
        form = self.form("confirm")
        form["status_1"] = "Desconocido"
        response = self.client.post("/asistencia/1", data=form)
        self.assertIn("estado inválido".encode(), response.data)
        self.assertEqual(self.count("attendance"), 0)
        del form["status_2"]
        response = self.client.post("/asistencia/1", data=form)
        self.assertIn("estado inválido".encode(), response.data)
        self.assertEqual(self.count("attendance"), 0)
        form["day"] = "2026-02-31"
        self.assertEqual(self.client.post("/asistencia/1", data=form).status_code, 302)
        self.assertEqual(self.count("attendance"), 0)

    def test_existing_change_log_migrates_without_losing_history(self):
        legacy = Path(self.temp.name) / "legacy.db"
        with sqlite3.connect(legacy) as con:
            con.execute("""CREATE TABLE change_log (id INTEGER PRIMARY KEY, teacher_id INTEGER NOT NULL,
                subject_id INTEGER NOT NULL, student_id INTEGER NOT NULL, day TEXT NOT NULL,
                previous_status TEXT, new_status TEXT NOT NULL, changed_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
            con.execute("INSERT INTO change_log(teacher_id,subject_id,student_id,day,new_status) VALUES(1,1,1,'2026-03-04','Presente')")
        module.DB_PATH = legacy
        module.init_db()
        with module.connect() as con:
            row = con.execute("SELECT new_status,previous_note,new_note FROM change_log").fetchone()
        con.close()
        self.assertEqual(tuple(row), ("Presente", None, None))


if __name__ == "__main__":
    unittest.main()
