# FireVision AI — Phase 1 — FYP 1 | MID: Core Detection Pipeline

Yeh guide sirf is repo (`FYP-Fire-Detection-System-Phase-01`) ke features ke liye hai. Poora project `FYP-Fire-Detection-System` repo mein hai; yeh us ka hissa hai,
jo FYP roadmap ke mutabiq kaata gaya hai.

## Is repo mein kya hai

### FYP 1 | MID — Core Detection Pipeline
- Project setup (`setup.ps1`, `start.ps1`, `stop.ps1`), SQL Server database (`SentinelDb`), login aur user roles (Admin / Operator)
- Cameras add, edit aur delete karna (**Live Cameras** page par **+ Camera**: Imou/Dahua ya Hikvision ka sirf IP aur password, link khud banta hai; CCTV ya Drone; MJPEG, HLS, MP4 ya Simulated; RTSP link AI service ke liye)
- AI service: aag (fire), dhuwan (smoke) aur insaan (person) detection, bounding boxes ke saath (YOLOX-Tiny ONNX models, CPU par)
- **AI Settings** page: AI service online hai ya nahi, kaun se models load hain, aur ek tasveer upload kar ke test
- Basic incident banna: aag, dhuwan ya khatre mein insaan dikhe to incident khulta hai (severity ke saath) aur **Resolve** hota hai
- Live dashboard: **Overview** (building status, KPIs), **Live Cameras** (CCTV wall, FIRE/SMOKE DETECTED banner, boxes ka overlay, AI heatmap), **Incidents** list, upar status banner, alarm ki awaaz, aur **System Health** page
- Simulator (`.\start.ps1 -Simulator`): bina asli camera ke nakli camera frames aur aag ka demo

## Kya is repo mein NAHI hai (agle phases mein)

- **FYP 1 | FINAL: incident history aur false alarm, Email/Telegram alerts, emergency dispatch, camera-lost alerts, sensors, sprinklers, activity log** → repo `FYP-Fire-Detection-System-Phase-01-Phase-02`
- **FYP 2 | MID: floor plans, camera calibration, evacuation routes, risk heatmap, occupancy aur crowd alerts** → repo `FYP-Fire-Detection-System-Phase-01-Phase-02-Phase-03`
- **FYP 2 | FINAL: Reports & Analytics aur model accuracy, AI sensitivity slider, SMS/WhatsApp/Firebase/Web Push/GSM, HTTPS, aur asli hardware validation** → repo `FYP-Fire-Detection-System (poora project)`

## Shuru karna

1. `powershell -ExecutionPolicy Bypass -File .\setup.ps1`: Python, ODBC, SQL Server Express, dono venv, `.env`, database
   aur tables, sab khud banata hai aur application chala deta hai.
2. Login: email aur password `.env` mein `Seed__AdminEmail` aur `Seed__AdminPassword` hain.
3. Doosre PC ka database chahiye to (optional): `.\database\load.ps1 -Server 'localhost\SQLEXPRESS'` (local `SentinelDb` OVERWRITE hota hai).
4. Agli dafa: `.\start.ps1` (ya `.\start.ps1 -Simulator`), phir http://localhost:5291. Band karna: `.\stop.ps1`.

Database ka schema poore project wala hai (saari tables), is liye yahi database agle phase ke repo ke saath bhi chalta hai.

## Har feature kaise istemal karein

### 1. Login
1. `.\start.ps1` chalayein aur http://localhost:5291 kholein.
2. `.env` wale `Seed__AdminEmail` aur `Seed__AdminPassword` se login karein. Ghalat password par error aata hai.
3. Admin sab kuch kar sakta hai; Operator dekh aur incident resolve kar sakta hai, lekin cameras nahi badal sakta.

### 2. Camera add karna (Admin)
1. **Live Cameras** page par **+ Camera** dabayein. Id, naam, type (CCTV/Drone) aur area (jaise `Ground Floor - Lobby`) likhein.
2. **Camera company** chunein (Imou / Dahua ya Hikvision), phir IP, password aur camera number: link khud banta hai. NVR ho to NVR ka IP, aur har camera ka number alag (1, 2, 3...). Ghalat number = ghalat camera ki video.
3. Doosri company ya apna link: **Other: I have the link**. Format **Mjpeg**, **Hls** ya **Mp4**; RTSP link ke liye **Mjpeg** (video bhi dikhe, `start.ps1` ka converter khud chalta hai) ya **Simulated** (sirf AI ke dabbe).
4. Save karein. AI service ek minute ke andar naya camera parhna shuru kar deti hai. Password dashboard par `***` dikhta hai.
5. Edit ya Delete bhi isi page se (delete se pehle tasdeeq poochi jati hai).

Asli IP camera na ho to: `ai-service\.venv\Scripts\python ai-service\tools\mjpeg_camera.py 0` (laptop webcam) phir link `http://127.0.0.1:8090/video`, format Mjpeg.

### 3. AI detection dekhna
1. **Live Cameras** kholein. Har tile par AI ke dabbe hain: laal = aag, naranji = dhuwan, hara = insaan.
2. Aag ya dhuwan dikhe to tile par **FIRE DETECTED** / **SMOKE DETECTED** banner aata hai aur woh camera sab se pehle aata hai.
3. Tile par click: side panel mein log, khatre mein log, aag ka size aur "Open incident #" link.
4. "AI heatmap" checkbox se dikhta hai ke haal hi mein aag/dhuwan kahan dekha gaya.

### 4. AI Settings
1. **AI Settings** kholein: AI service ONLINE/OFFLINE, har model (person, fire_smoke) load hai ya nahi, aur us ka threshold.
2. **Test with a picture**: PNG/JPG chunein → **Analyze**. Dabbe aur table dikhte hain. Is se koi incident nahi khulta.

### 5. Incidents
1. Aag, dhuwan ya khatre mein insaan dikhe (3 frames tak pakka hone par) to incident khulta hai, toast aata hai aur alarm bajta hai (upar speaker button se band).
2. **Incidents** page: Open / All. Incident par click se tafseel.
3. Khatra khatam ho to **Resolve**. Alarm ruk jata hai.

### 6. Overview aur System Health
1. **Overview**: building status (Safe / Needs your attention / Emergency), cameras, open incidents, aur cameras ki wall.
2. Upar status banner batata hai ke AI aur live link theek hain ya nahi.
3. **System Health**: Database, Django, AI service, AI models, cameras aur live updates ki haalat (Show details se poori table).

### 7. Simulator (bina camera demo)
`.\start.ps1 -Simulator` demo cameras ke liye nakli AI frames bhejta hai aur `Ground Floor - Warehouse` mein aag ka demo chalata hai. Har nakli frame par **SIMULATED** likha hota hai.



## Tests

```powershell
cd sentinel-django
.\.venv\Scripts\python manage.py test --noinput   # Django tests (khud ka test_SentinelDb, asli database ko nahi chhoota)
.\.venv\Scripts\python e2e\run.py                 # browser tests (Edge, test_SentinelDb_e2e)
```

Is repo ke nateeje (2026-12-18): Django **148 OK**, browser e2e **14/14**. Yeh ek run ka nateeja hai, guarantee nahi.

## Tasveerein

Tasveerein isi repo ki hain (2026-12-28), farzi (simulated) data ke saath.

**Camera tile (AI boxes)**

![Camera tile (AI boxes)](images/live-mjpeg-tile.png)

**AI Settings**

![AI Settings](images/ui-ai-settings.png)

**Live Cameras**

![Live Cameras](images/ui-cameras.png)

**Incidents**

![Incidents](images/ui-incidents.png)

**Login**

![Login](images/ui-login.png)

**Overview**

![Overview](images/ui-overview.png)

**Phone menu**

![Phone menu](images/ui-phone-menu.png)

**Phone par Overview**

![Phone par Overview](images/ui-phone-overview.png)

**Camera add karna (+ Camera)**

![Camera add karna](images/ui-camera-form.png)

**System Health**

![System Health](images/ui-notifications.png)

## Hadein

Production-ready ya safety-certified nahi. Abhi test nahi hua: asli RTSP camera par lamba test, asli aag ki footage par lambi testing, aur tablet layout.
