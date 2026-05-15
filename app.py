from flask import Flask, request, jsonify, render_template
from flask_cors import CORS
import sqlite3
import csv
import io
import uuid
from datetime import datetime
from geopy.distance import geodesic

app = Flask(__name__)
CORS(app)
DATABASE = 'gps_data.db'


def get_db():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS devices (
            device_id VARCHAR(20) PRIMARY KEY,
            device_name VARCHAR(50),
            description TEXT,
            registered_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS track_sessions (
            session_id VARCHAR(20) PRIMARY KEY,
            device_id VARCHAR(20) NOT NULL,
            start_time DATETIME NOT NULL,
            end_time DATETIME,
            point_count INTEGER DEFAULT 0,
            total_distance REAL DEFAULT 0,
            avg_speed REAL DEFAULT 0,
            FOREIGN KEY (device_id) REFERENCES devices(device_id)
        );

        CREATE TABLE IF NOT EXISTS gps_tracks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_id VARCHAR(20) NOT NULL,
            record_time DATETIME NOT NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            altitude REAL,
            speed REAL,
            heading REAL,
            satellites INTEGER,
            hdop REAL,
            session_id VARCHAR(20),
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (session_id) REFERENCES track_sessions(session_id)
        );

        CREATE INDEX IF NOT EXISTS idx_device_time ON gps_tracks(device_id, record_time);
        CREATE INDEX IF NOT EXISTS idx_record_time ON gps_tracks(record_time);
        CREATE INDEX IF NOT EXISTS idx_session ON gps_tracks(session_id);
    ''')

    # 兼容旧表：尝试添加新字段
    try:
        conn.execute('ALTER TABLE gps_tracks ADD COLUMN heading REAL')
    except:
        pass
    try:
        conn.execute('ALTER TABLE gps_tracks ADD COLUMN hdop REAL')
    except:
        pass

    conn.commit()
    conn.close()


# ------------------- API 接口 -------------------

@app.route('/api/upload', methods=['POST'])
def upload_csv():
    if 'file' not in request.files:
        return jsonify({'status': 'error', 'message': '未选择文件'}), 400

    file = request.files['file']
    device_id = request.form.get('device_id', 'GPS-001')

    if file.filename == '':
        return jsonify({'status': 'error', 'message': '文件名为空'}), 400

    stream = io.StringIO(file.stream.read().decode('utf-8'))
    reader = csv.reader(stream)
    header = next(reader, None)  # 跳过表头

    conn = get_db()
    session_id = str(uuid.uuid4())[:8]
    points = []

    for row in reader:
        if len(row) < 9:
            continue
        try:
            # 解析日期和时间：2026-4-26, 11:31:56
            date_str = row[0].strip()
            time_str = row[1].strip()
            parts = date_str.split('-')
            if len(parts) == 3:
                year, month, day = int(parts[0]), int(parts[1]), int(parts[2])
                record_time = f"{year:04d}-{month:02d}-{day:02d} {time_str}"
            else:
                continue

            lat = float(row[2])
            lng = float(row[3])
            alt = float(row[4]) if row[4] else None
            speed = float(row[5]) if row[5] else None  # km/h
            heading = float(row[6]) if row[6] else None
            satellites = int(row[7]) if row[7] else None
            hdop = float(row[8]) if row[8] else None

            points.append((device_id, record_time, lat, lng, alt, speed, heading, satellites, hdop, session_id))
        except (ValueError, IndexError):
            continue

    if not points:
        return jsonify({'status': 'error', 'message': '无有效数据'}), 400

    # 批量插入
    conn.executemany('''
        INSERT INTO gps_tracks (device_id, record_time, latitude, longitude, altitude, speed, heading, satellites, hdop, session_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', points)

    # 计算统计信息
    start_time = points[0][1]
    end_time = points[-1][1]
    point_count = len(points)

    total_distance = 0
    for i in range(1, len(points)):
        coord1 = (points[i - 1][2], points[i - 1][3])
        coord2 = (points[i][2], points[i][3])
        total_distance += geodesic(coord1, coord2).kilometers

    avg_speed = (total_distance / ((point_count * 5) / 3600)) if point_count > 0 else 0

    conn.execute('''
        INSERT OR IGNORE INTO devices (device_id, device_name) VALUES (?, ?)
    ''', (device_id, f'追踪器-{device_id}'))

    conn.execute('''
        INSERT INTO track_sessions (session_id, device_id, start_time, end_time, point_count, total_distance, avg_speed)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (session_id, device_id, start_time, end_time, point_count, round(total_distance, 3), round(avg_speed, 2)))

    conn.commit()
    conn.close()

    return jsonify({
        'status': 'success',
        'message': f'导入成功，共{point_count}条记录',
        'session_id': session_id,
        'point_count': point_count
    })


@app.route('/api/tracks', methods=['GET'])
def get_tracks():
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 100, type=int)
    device_id = request.args.get('device_id', '')
    session_id = request.args.get('session_id', '')

    conn = get_db()
    query = 'SELECT * FROM gps_tracks WHERE 1=1'
    params = []

    if device_id:
        query += ' AND device_id = ?'
        params.append(device_id)
    if session_id:
        query += ' AND session_id = ?'
        params.append(session_id)

    count = conn.execute(query.replace('SELECT *', 'SELECT COUNT(*)'), params).fetchone()[0]

    offset = (page - 1) * per_page
    query += ' ORDER BY record_time LIMIT ? OFFSET ?'
    params.extend([per_page, offset])

    rows = conn.execute(query, params).fetchall()
    conn.close()

    return jsonify({
        'total': count,
        'page': page,
        'per_page': per_page,
        'data': [dict(row) for row in rows]
    })


@app.route('/api/tracks/search', methods=['GET'])
def search_tracks():
    start_time = request.args.get('start_time', '')
    end_time = request.args.get('end_time', '')
    min_lat = request.args.get('min_lat', type=float)
    max_lat = request.args.get('max_lat', type=float)
    min_lng = request.args.get('min_lng', type=float)
    max_lng = request.args.get('max_lng', type=float)

    conn = get_db()
    query = 'SELECT * FROM gps_tracks WHERE 1=1'
    params = []

    if start_time:
        query += ' AND record_time >= ?'
        params.append(start_time)
    if end_time:
        query += ' AND record_time <= ?'
        params.append(end_time)
    if min_lat is not None:
        query += ' AND latitude >= ?'
        params.append(min_lat)
    if max_lat is not None:
        query += ' AND latitude <= ?'
        params.append(max_lat)
    if min_lng is not None:
        query += ' AND longitude >= ?'
        params.append(min_lng)
    if max_lng is not None:
        query += ' AND longitude <= ?'
        params.append(max_lng)

    query += ' ORDER BY record_time LIMIT 5000'
    rows = conn.execute(query, params).fetchall()
    conn.close()

    return jsonify({
        'count': len(rows),
        'data': [dict(row) for row in rows]
    })


@app.route('/api/sessions', methods=['GET'])
def get_sessions():
    conn = get_db()
    rows = conn.execute('''
        SELECT ts.*, d.device_name 
        FROM track_sessions ts
        LEFT JOIN devices d ON ts.device_id = d.device_id
        ORDER BY ts.start_time DESC
    ''').fetchall()
    conn.close()
    return jsonify({'data': [dict(row) for row in rows]})


@app.route('/api/sessions/<session_id>', methods=['GET'])
def get_session_points(session_id):
    conn = get_db()
    rows = conn.execute('''
        SELECT latitude, longitude, record_time, altitude, speed, heading, satellites, hdop
        FROM gps_tracks 
        WHERE session_id = ?
        ORDER BY record_time
    ''', (session_id,)).fetchall()
    conn.close()
    return jsonify({'data': [dict(row) for row in rows]})


@app.route('/api/stats', methods=['GET'])
def get_stats():
    conn = get_db()
    total_points = conn.execute('SELECT COUNT(*) FROM gps_tracks').fetchone()[0]
    total_sessions = conn.execute('SELECT COUNT(*) FROM track_sessions').fetchone()[0]
    total_distance = conn.execute('SELECT SUM(total_distance) FROM track_sessions').fetchone()[0] or 0
    stats = conn.execute('''
        SELECT device_id, COUNT(*) as point_count, 
               MIN(record_time) as first_record, MAX(record_time) as last_record
        FROM gps_tracks 
        GROUP BY device_id
    ''').fetchall()
    conn.close()

    return jsonify({
        'total_points': total_points,
        'total_sessions': total_sessions,
        'total_distance_km': round(total_distance, 2),
        'device_stats': [dict(row) for row in stats]
    })


@app.route('/api/devices', methods=['GET'])
def get_devices():
    conn = get_db()
    rows = conn.execute('SELECT * FROM devices ORDER BY registered_at DESC').fetchall()
    conn.close()
    return jsonify({'data': [dict(row) for row in rows]})


@app.route('/')
def index():
    return render_template('index.html')


if __name__ == '__main__':
    init_db()
    app.run(debug=True, port=5000)