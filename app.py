from flask import Flask, render_template, request, send_file, jsonify, abort
from werkzeug.utils import secure_filename
import os
import subprocess
import uuid
from pathlib import Path
import threading
import time
import shutil
from datetime import datetime, timedelta

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024 * 1024  # 10GB max file size
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['OUTPUT_FOLDER'] = 'outputs'
app.config['CLEANUP_INTERVAL'] = 3600  # Clean up files older than 1 hour

# Create necessary folders
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['OUTPUT_FOLDER'], exist_ok=True)

# Store conversion progress
conversion_progress = {}

ALLOWED_EXTENSIONS = {'mp4', 'avi', 'mov', 'mkv', 'flv', 'wmv', 'webm', 'mpeg', 'mpg', '3gp', 'm4v', 'ogv'}
OUTPUT_FORMATS = ['mp4', 'avi', 'mov', 'mkv', 'webm', 'gif']

def allowed_file(filename):
    """Check if file extension is allowed"""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def sanitize_path(path):
    """Prevent directory traversal attacks"""
    return os.path.normpath(path).lstrip('/\\')

def cleanup_old_files():
    """Remove files older than CLEANUP_INTERVAL seconds"""
    now = time.time()
    for folder in [app.config['UPLOAD_FOLDER'], app.config['OUTPUT_FOLDER']]:
        for filename in os.listdir(folder):
            file_path = os.path.join(folder, filename)
            if os.path.isfile(file_path):
                file_time = os.path.getctime(file_path)
                if now - file_time > app.config['CLEANUP_INTERVAL']:
                    try:
                        os.remove(file_path)
                    except OSError:
                        pass

def convert_video(input_path, output_path, output_format, reencode, task_id):
    """Convert video using ffmpeg with progress tracking"""
    try:
        # Get video duration for progress calculation
        duration_cmd = [
            'ffprobe', '-v', 'error', '-show_entries',
            'format=duration', '-of', 'default=noprint_wrappers=1:nokey=1',
            input_path
        ]
        duration_output = subprocess.check_output(duration_cmd, stderr=subprocess.STDOUT).decode().strip()
        if not duration_output or duration_output == 'N/A':
            raise ValueError("Could not determine video duration")
        duration = float(duration_output)
        
        # Build ffmpeg command
        cmd = ['ffmpeg', '-i', input_path, '-y']
        
        if reencode:
            # Full re-encode with web-compatible codecs
            if output_format == 'gif':
                cmd.extend(['-vf', 'fps=10,scale=480:-1:flags=lanczos', '-c:v', 'gif', '-an'])
            else:
                # H.264 video + AAC audio for maximum web compatibility
                cmd.extend([
                    '-map', '0:v:0',           # Map first video stream
                    '-map', '0:a:0?',          # Map first audio stream if it exists
                    '-c:v', 'libx264',         # H.264 video codec
                    '-preset', 'medium',       # Encoding speed/quality balance
                    '-crf', '23',              # Quality (lower = better, 18-28 is good range)
                    '-pix_fmt', 'yuv420p',     # Pixel format for web compatibility
                    '-c:a', 'aac',             # AAC audio codec
                    '-b:a', '192k',            # Audio bitrate (higher quality)
                    '-ar', '48000',            # Audio sample rate (48kHz standard)
                    '-movflags', '+faststart'  # Enable streaming (web optimization)
                ])
        else:
            # Fast copy without re-encoding (may have compatibility issues)
            if output_format != 'gif':
                cmd.extend(['-c', 'copy'])
            else:
                # For GIF without re-encode, we still need to process it
                cmd.extend(['-vf', 'fps=10,scale=480:-1:flags=lanczos', '-c:v', 'gif', '-an'])
        
        cmd.extend(['-progress', 'pipe:1', output_path])
        
        # Run ffmpeg
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True
        )
        
        # Track progress
        start_time = time.time()
        last_update = start_time
        for line in process.stdout:
            if 'out_time_ms' in line:
                time_ms = int(line.split('=')[1])
                progress = min(int((time_ms / 1000000) / duration * 100), 99)
                current_time = time.time()
                # Update progress at most once per second
                if current_time - last_update > 1:
                    conversion_progress[task_id]['progress'] = progress
                    conversion_progress[task_id]['eta'] = max(0, int((duration - time_ms/1000000) * (current_time - start_time) / (time_ms/1000000)))
                    last_update = current_time
        
        process.wait()
        
        if process.returncode == 0:
            conversion_progress[task_id]['progress'] = 100
            conversion_progress[task_id]['status'] = 'completed'
            conversion_progress[task_id]['output_file'] = os.path.basename(output_path)
            conversion_progress[task_id]['eta'] = 0
        else:
            conversion_progress[task_id]['status'] = 'failed'
            conversion_progress[task_id]['error'] = 'Conversion failed with exit code {}'.format(process.returncode)
            
    except subprocess.CalledProcessError as e:
        conversion_progress[task_id]['status'] = 'failed'
        conversion_progress[task_id]['error'] = 'FFmpeg error: {}'.format(e.output.decode() if e.output else str(e))
    except Exception as e:
        conversion_progress[task_id]['status'] = 'failed'
        conversion_progress[task_id]['error'] = 'Unexpected error: {}'.format(str(e))
    finally:
        # Clean up input file after conversion
        try:
            if os.path.exists(input_path):
                os.remove(input_path)
        except OSError:
            pass

@app.route('/')
def index():
    return render_template('index.html', formats=OUTPUT_FORMATS)

@app.route('/upload', methods=['POST'])
def upload_files():
    if 'files[]' not in request.files:
        return jsonify({'error': 'No files uploaded'}), 400
    
    files = request.files.getlist('files[]')
    output_format = request.form.get('format', 'mp4')
    reencode = request.form.get('reencode') == 'true'
    
    if not files or files[0].filename == '':
        return jsonify({'error': 'No files selected'}), 400
    
    # Validate output format
    if output_format not in OUTPUT_FORMATS:
        return jsonify({'error': 'Invalid output format'}), 400
    
    task_ids = []
    
    for file in files:
        if file and allowed_file(file.filename):
            # Generate unique task ID
            task_id = str(uuid.uuid4())
            filename = secure_filename(file.filename)
            
            # Sanitize and create paths
            input_path = os.path.join(app.config['UPLOAD_FOLDER'], f"{task_id}_{filename}")
            input_path = sanitize_path(input_path)
            
            # Save uploaded file
            file.save(input_path)
            
            # Prepare output path
            output_filename = f"{Path(filename).stem}_{task_id}.{output_format}"
            output_path = os.path.join(app.config['OUTPUT_FOLDER'], output_filename)
            output_path = sanitize_path(output_path)
            
            # Initialize progress tracking
            conversion_progress[task_id] = {
                'filename': filename,
                'original_size': os.path.getsize(input_path),
                'progress': 0,
                'status': 'processing',
                'output_file': None,
                'eta': 0
            }
            
            # Start conversion in background thread
            thread = threading.Thread(
                target=convert_video,
                args=(input_path, output_path, output_format, reencode, task_id)
            )
            thread.start()
            
            task_ids.append(task_id)
        else:
            return jsonify({'error': f'File {file.filename} has an unsupported format'}), 400
    
    return jsonify({'task_ids': task_ids})

@app.route('/progress/<task_id>')
def get_progress(task_id):
    if task_id in conversion_progress:
        return jsonify(conversion_progress[task_id])
    return jsonify({'error': 'Task not found'}), 404

@app.route('/download/<path:filename>')
def download_file(filename):
    # Sanitize filename to prevent directory traversal
    filename = sanitize_path(filename)
    file_path = os.path.join(app.config['OUTPUT_FOLDER'], filename)
    
    if os.path.exists(file_path):
        # Add cleanup timestamp to file metadata
        conversion_progress[filename] = {
            'downloaded': True,
            'download_time': datetime.now().isoformat()
        }
        return send_file(file_path, as_attachment=True)
    return abort(404)

@app.template_filter('basename')
def basename_filter(path):
    return os.path.basename(path)

@app.template_filter('filesizeformat')
def filesizeformat(value):
    """Format file size in human readable format"""
    for unit in ['B', 'KB', 'MB', 'GB']:
        if value < 1024.0:
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"

# Start cleanup thread
cleanup_thread = threading.Thread(target=lambda: [time.sleep(app.config['CLEANUP_INTERVAL']) or cleanup_old_files() for _ in iter(int, 1)], daemon=True)
cleanup_thread.start()

if __name__ == '__main__':
    app.run(debug=True, threaded=True)