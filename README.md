# CECY_ASISTE

Aplicación web Flask para profesores (SQLite local y PostgreSQL/Neon en Render): importa listas PDF, muestra una vista previa, organiza grupos/materias/alumnos, registra asistencia, consulta historial y genera PDF en dos estilos. El nombre visible del producto es CECY_ASISTE.

En Render puede usar PostgreSQL de Neon; sin `DATABASE_URL`, conserva SQLite para desarrollo local.

## Ejecutar en Windows / VS Code
```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python app.py
```
Abrir `http://127.0.0.1:5000`.

La primera visita permite crear la cuenta inicial del profesor. Después el registro público se cierra y solo queda el inicio de sesión.

## Desplegar en Render + Neon
1. Sube el código a un repositorio privado de GitHub. No incluyas `instance/`, `uploads/`, archivos `.env` ni la base local.
2. Crea una base de datos en Neon y copia su cadena de conexión PostgreSQL (con SSL).
3. En Render, crea un **Blueprint** desde ese repositorio y confirma la configuración de `render.yaml`.
4. Cuando Render lo solicite, agrega `DATABASE_URL` con la cadena de Neon. Render generará `CECY_ASISTE_SECRET_KEY`; no compartas ni publiques ninguno de estos valores.
5. Espera el despliegue y abre la URL de Render. Neon se inicializa automáticamente; crea la primera cuenta docente desde el registro.

La aplicación mantiene SQLite en la computadora y **no copia los datos locales a Neon**. La base desplegada inicia vacía. Los justificantes se guardan en la base de datos; los PDF de importación y vistas previas sin confirmar son temporales y pueden desaparecer cuando Render reinicie el servicio. Los respaldos de datos de Neon deben configurarse por separado.

## Funciones incluidas
- Panel visual con indicadores y tarjetas de grupos.
- Importación PDF con vista previa editable, texto original detectado y cancelación.
- La vista previa organiza los alumnos por grupo, muestra alumnos únicos, filas del PDF y materias detectadas. Si un alumno aparece en más de una materia del mismo grupo, se conserva la fila para revisar la materia, pero se cuenta una sola vez. Los registros sin grupo quedan separados para corregirse; el sistema no inventa nombres ni grupos.
- Detección orientativa de encabezados y filas de alumnos del formato CECyTEM; se deben revisar los resultados.
- Los registros requieren grupo, número de lista, matrícula y nombre. La materia es opcional; se avisa de datos incompletos o contradictorios.
- Las matrículas repetidas dentro del grupo no crean otro alumno ni sobrescriben los datos existentes. Se conserva el historial de importaciones, no el PDF original.
- Agregar alumnos y materias manualmente.
- Pase de lista por fecha: los alumnos sin registro aparecen presentes; los registros existentes se conservan al editarlos.
- Al guardar, filtrar o ejecutar acciones que vuelven a la misma pantalla, se conserva la posición del formulario o de la lista.
- Búsqueda por nombre o matrícula, contadores del grupo, marcado de todos presentes y confirmación antes de guardar.
- El pase de lista avisa antes de descartar cambios, confirma el marcado masivo y adapta la lista a pantallas pequeñas. La importación y el guardado muestran su estado de carga.
- Historial por fecha con acceso a edición y bitácora de cambios de estado y observación. Las observaciones de cambios anteriores a esta función no están disponibles en la bitácora.
- Justificantes por materia, alumno y fecha, con comprobante PDF/JPG/PNG de hasta 10 MB y bitácora de estados. Aprobarlos no modifica la asistencia: el docente debe cambiarla y confirmarla por separado.
- PDF de lista compacta y reporte detallado con estadísticas, por día, semana (lunes a domingo), mes o periodo personalizado, con inicio y fin opcionales (al menos uno). El porcentaje de asistencia es presentes dividido entre los registros guardados; las fechas sin registro no se incluyen.
- Aislamiento de datos por cuenta de profesor.
- Bitácora de cambios de estado e historial de importaciones.

## Importante
1. La lectura del PDF depende de que tenga texto seleccionable y de que sus encabezados/filas coincidan con los patrones del parser. La vista previa permite detectar problemas antes de importar.
2. Si el PDF está escaneado, necesita OCR; actualmente no se ejecuta OCR. `extract_pdf_page_text` es el punto de integración previsto para un motor local que devuelva el texto de cada página. El documento no se envía a servicios externos.
3. El PDF institucional es información personal: trabaja con documentos autorizados, no publiques datos reales en repositorios públicos y protege la base de datos.
4. En producción, configura `CECY_ASISTE_SECRET_KEY` y `DATABASE_URL`; la aplicación rechaza iniciar si faltan. La cookie de sesión se marca como segura y el servidor de Render se inicia con Gunicorn. `ASISTEPRO_SECRET_KEY` se conserva como alias local por compatibilidad.
5. Los reportes son documentos de CECY_ASISTE, no plantillas oficiales certificadas.
6. Los comprobantes se guardan en la base de datos, fuera de `static`, y solo puede descargarlos el profesor propietario. Protege la base de datos y sus respaldos: contienen datos personales y los documentos no están cifrados por la aplicación. La base local se mantiene en `instance/asistepro.db`.

## Estructura
- `app.py`: rutas, base de datos, importador y generación PDF.
- `templates/`: pantallas HTML.
- `static/css/style.css`: diseño.
- `static/js/app.js`: interacciones.
- `render.yaml`: configuración de despliegue para Render.
- `instance/asistepro.db`: se crea automáticamente.
- `uploads/`: archivos temporales de importación.
