import json
import yaml
import time
import os
import re
import shutil
import argparse
import zipfile
import requests
import boto3
from urllib.parse import urlparse, parse_qs
from boto3.s3.transfer import TransferConfig
from google.cloud import storage
from azure.storage.blob import BlobServiceClient
import wizard
import platform
import subprocess
import sys
import urllib3


def read_config(path=''):
    if path == '':
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.yaml')
    with open(path, 'r') as config_file:
        return yaml.full_load(config_file)


class Atlassian:
    def __init__(self, config):
        self.config = config
        self.session = requests.Session()
        self.session.auth = (config['USER_EMAIL'], config['API_TOKEN'])
        self.session.headers.update({'Content-Type': 'application/json', 'Accept': 'application/json'})
        self.payload = {"cbAttachments": self.config['INCLUDE_ATTACHMENTS'], "exportToCloud": "true"}
        self.start_confluence_backup = 'https://{}/wiki/rest/obm/1.0/runbackup'.format(self.config['HOST_URL'])
        self.start_jira_backup = 'https://{}/rest/backup/1/export/runbackup'.format(self.config['HOST_URL'])
        self.get_last_jira_backup = 'https://{}/rest/backup/1/export/lastTaskId'.format(self.config['HOST_URL'])
        self.backup_status = {}
        self.wait = 10

    def generate_filename(self, backup_url, backup_type='jira'):
        """
        Generate filename based on config or default pattern.
        Supports placeholders:
        - {timestamp} - Current timestamp in format DDMMYYYY_HHMM
        - {date} - Current date in format YYYY-MM-DD
        - {time} - Current time in format HHMM
        - {uuid} - UUID from backup URL
        - {type} - Backup type (jira or confluence)
        """
        uuid = backup_url.split('/')[-1].replace('?fileId=', '')
        timestamp = time.strftime('%d%m%Y_%H%M')

        custom_pattern = self.config.get('CUSTOM_FILENAME', {})

        if backup_type == 'confluence':
            pattern = custom_pattern.get('CONFLUENCE', '')
        else:
            pattern = custom_pattern.get('JIRA', '')

        if pattern:
            filename = pattern.format(
                timestamp=timestamp,
                date=time.strftime('%Y-%m-%d'),
                time=time.strftime('%H%M'),
                uuid=uuid,
                type=backup_type
            )
            if not filename.endswith('.zip'):
                filename += '.zip'
            return filename
        else:
            return '{type}_{timestamp}_{uuid}.zip'.format(type=backup_type, timestamp=timestamp, uuid=uuid)

    def create_confluence_backup(self):
        backup = self.session.post(self.start_confluence_backup, data=json.dumps(self.payload))

        if backup.status_code not in (200, 406):
            raise Exception(backup, backup.text)

        print('-> Backup process successfully started')
        confluence_backup_status = 'https://{}/wiki/rest/obm/1.0/getprogress'.format(self.config['HOST_URL'])
        time.sleep(self.wait)
        while 'fileName' not in self.backup_status.keys():
            self.backup_status = json.loads(self.session.get(confluence_backup_status).text)
            print('Current status: {progress}; {description}'.format(
                progress=self.backup_status['alternativePercentage'],
                description=self.backup_status['currentStatus']))
            time.sleep(self.wait)
        return 'https://{url}/wiki/download/{file_name}'.format(
            url=self.config['HOST_URL'], file_name=self.backup_status['fileName'])

    def get_existing_jira_backup(self):
        """
        Check if there is an existing Jira backup that has not been downloaded locally.
        Returns the backup download URL if one is found and not already present, else None.
        Intended to detect backups created manually via the web UI.
        """
        try:
            resp = self.session.get(self.get_last_jira_backup)
            if resp.status_code != 200:
                return None
            task_id = resp.text.strip()
            if not task_id:
                return None
            jira_backup_status = 'https://{jira_host}/rest/backup/1/export/getProgress?taskId={task_id}'.format(
                jira_host=self.config['HOST_URL'], task_id=task_id)
            status = json.loads(self.session.get(jira_backup_status).text)
            if 'result' not in status:
                return None
            backup_url = '{prefix}/{result_id}'.format(
                prefix='https://' + self.config['HOST_URL'] + '/plugins/servlet',
                result_id=status['result'])
            if not self.is_already_downloaded(backup_url):
                return backup_url
        except Exception:
            pass
        return None

    def create_jira_backup(self):
        if self.config.get('CHECK_EXISTING_BACKUP', False):
            existing_url = self.get_existing_jira_backup()
            if existing_url:
                print('-> Found existing Jira backup not yet downloaded locally: {}'.format(existing_url))
                print('-> Skipping new backup creation and using existing backup.')
                return existing_url

        backup = self.session.post(self.start_jira_backup, data=json.dumps(self.payload))
        task_id = ""

        if backup.status_code == 412:
            print('-> Backup already exists. Atlassian said: {}'.format(backup.text))
            backup = self.session.get(self.get_last_jira_backup)
            if backup.status_code == 200:
                print('-> Downloading existing backup: taskId={}'.format(task_id))
                task_id = backup.text
            else:
                raise Exception(backup, backup.text)

        elif backup.status_code == 200:
            task_id = json.loads(backup.text)['taskId']
            print('-> Backup process successfully started: taskId={}'.format(task_id))
        else:
            raise Exception(backup, backup.text)

        jira_backup_status = 'https://{jira_host}/rest/backup/1/export/getProgress?taskId={task_id}'.format(
            jira_host=self.config['HOST_URL'], task_id=task_id)
        time.sleep(self.wait)
        while 'result' not in self.backup_status.keys():
            self.backup_status = json.loads(self.session.get(jira_backup_status).text)
            print('Current status: {status} {progress}; {description}'.format(
                status=self.backup_status['status'],
                progress=self.backup_status['progress'],
                description=self.backup_status['description']))
            time.sleep(self.wait)
        return '{prefix}/{result_id}'.format(
            prefix='https://' + self.config['HOST_URL'] + '/plugins/servlet', result_id=self.backup_status['result'])

    def _registry_path(self):
        """Return the path to the local backup registry JSON file."""
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'backups', '.backup_registry.json')

    def _load_registry(self):
        """Load the local backup registry, returning an empty dict on error."""
        path = self._registry_path()
        if os.path.exists(path):
            try:
                with open(path, 'r') as f:
                    return json.load(f)
            except (json.JSONDecodeError, IOError):
                return {}
        return {}

    def _save_registry(self, data):
        """Persist the backup registry to disk."""
        path = self._registry_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            json.dump(data, f, indent=2)

    def _record_uuid_in_registry(self, uuid, filename='', backup_type=''):
        """Record a backup UUID in the local registry after it has been processed."""
        registry = self._load_registry()
        registry[uuid] = {
            'filename': filename,
            'backup_type': backup_type,
            'downloaded_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        }
        self._save_registry(registry)
        print('-> Recorded UUID {} in local backup registry'.format(uuid))

    def is_already_downloaded(self, backup_url):
        """
        Check if a backup with the same UUID as in backup_url already exists
        in the local backups directory or in the local backup registry
        (for backups that were unzipped and whose zip was subsequently removed).
        Returns the existing filename if found, None otherwise.
        """
        parsed = urlparse(backup_url)
        qs = parse_qs(parsed.query)
        if 'fileId' in qs:
            backup_id = qs['fileId'][0]
        else:
            backup_id = parsed.path.split('/')[-1]

        # Validate that it looks like a UUID (8-4-4-4-12 hex groups)
        uuid_pattern = re.compile(
            r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',
            re.IGNORECASE
        )
        if not uuid_pattern.match(backup_id):
            return None

        # Match the UUID precisely: surrounded by non-UUID characters or string boundaries
        match_pattern = re.compile(r'(?<![0-9a-fA-F\-])' + re.escape(backup_id) + r'(?![0-9a-fA-F\-])')
        backups_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'backups')
        if os.path.isdir(backups_dir):
            for filename in os.listdir(backups_dir):
                if match_pattern.search(filename):
                    return filename

        # Also check the local registry for backups that were unzipped (zip deleted).
        # UUIDs are stored in lowercase; normalise the lookup accordingly.
        registry = self._load_registry()
        entry = registry.get(backup_id.lower())
        if entry is not None:
            return entry.get('filename') or backup_id

        return None

    def download_file(self, url, local_filename, max_retries=5):
        print('-> Downloading file from URL: {}'.format(url))
        file_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'backups', local_filename)

        # check if alredy downloaded partially
        downloaded_bytes = 0
        if os.path.exists(file_path):
            downloaded_bytes = os.path.getsize(file_path)
            print('-> Resuming download from byte {}'.format(downloaded_bytes))

        for attempt in range(max_retries):
            try:
                headers = {}
                if downloaded_bytes > 0:
                    headers['Range'] = f'bytes={downloaded_bytes}-'

                r = self.session.get(url, stream=True, headers=headers, timeout=60)

                # get complete size
                if 'content-range' in r.headers:
                    total_size = int(r.headers['content-range'].split('/')[-1])
                elif 'content-length' in r.headers:
                    total_size = int(r.headers['content-length']) + downloaded_bytes
                else:
                    total_size = 0

                mode = 'ab' if downloaded_bytes > 0 else 'wb'

                with open(file_path, mode) as file_:
                    for chunk in r.iter_content(chunk_size=1024 * 1024):  # 1MB chunks
                        if chunk:
                            file_.write(chunk)
                            downloaded_bytes += len(chunk)

                            # show progress
                            if total_size > 0:
                                percent = (downloaded_bytes / total_size) * 100
                                downloaded_gb = downloaded_bytes / (1024**3)
                                total_gb = total_size / (1024**3)
                                print(f'\r-> Progress: {percent:.1f}% ({downloaded_gb:.2f} GB / {total_gb:.2f} GB)', end='', flush=True)

                print('\n-> Download completed: {}'.format(file_path))
                return file_path

            except (requests.exceptions.RequestException, urllib3.exceptions.ProtocolError) as e:
                print(f'\n-> Download interrupted: {e}')
                print(f'-> Retry {attempt + 1}/{max_retries} in 10 seconds...')
                time.sleep(10)

                # refresh downloaded_bytes for resume
                if os.path.exists(file_path):
                    downloaded_bytes = os.path.getsize(file_path)

        raise Exception(f'Download failed after {max_retries} retries')

    def unzip_backup(self, local_filename, backup_type='jira'):
        """
        Clear the destination directory, extract a downloaded backup zip into
        backups/<backup_type>/ and remove the zip file if extraction completes
        without errors.
        """
        zip_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'backups', local_filename)
        backups_dir = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'backups'))
        extract_dir = os.path.realpath(os.path.join(backups_dir, backup_type))

        if not os.path.exists(zip_path):
            print('-> Zip file not found, skipping unzip: {}'.format(zip_path))
            return

        # Safety check: ensure extract_dir is within backups_dir
        if os.path.commonpath([extract_dir, backups_dir]) != backups_dir:
            raise Exception('Extract directory is outside the backups directory: {}'.format(extract_dir))

        if os.path.exists(extract_dir):
            print('-> Clearing destination directory: {}'.format(extract_dir))
            shutil.rmtree(extract_dir)
        os.makedirs(extract_dir, exist_ok=True)
        print('-> Extracting {} to {}'.format(local_filename, extract_dir))

        try:
            with zipfile.ZipFile(zip_path, 'r') as zf:
                for member in zf.infolist():
                    member_path = os.path.realpath(os.path.join(extract_dir, member.filename))
                    if os.path.commonpath([member_path, extract_dir]) != extract_dir:
                        raise Exception('Zip slip attempt detected in member: {}'.format(member.filename))
                    zf.extract(member, extract_dir)
        except Exception as e:
            print('-> Extraction failed: {}. Zip file retained: {}'.format(e, zip_path))
            raise

        # Record the UUID in the local registry before the zip is removed so
        # is_already_downloaded() can still detect this backup on future runs.
        uuid_re = re.compile(
            r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}',
            re.IGNORECASE
        )
        m = uuid_re.search(local_filename)
        if m:
            self._record_uuid_in_registry(m.group(0).lower(), filename=local_filename, backup_type=backup_type)

        print('-> Extraction complete, removing zip: {}'.format(zip_path))
        os.remove(zip_path)

    def stream_to_s3(self, url, remote_filename):
        print('-> Streaming to S3')

        if self.config['UPLOAD_TO_S3']['AWS_ACCESS_KEY'] == '':
            s3_client = boto3.client('s3')
        else:
            s3_client = boto3.client(
                's3',
                aws_access_key_id=self.config['UPLOAD_TO_S3']['AWS_ACCESS_KEY'],
                aws_secret_access_key=self.config['UPLOAD_TO_S3']['AWS_SECRET_KEY'],
                region_name=self.config['UPLOAD_TO_S3']['AWS_REGION'],
                endpoint_url=self.config['UPLOAD_TO_S3']['AWS_ENDPOINT_URL'],
                use_ssl=self.config['UPLOAD_TO_S3']['AWS_IS_SECURE']
            )

        bucket_name = self.config['UPLOAD_TO_S3']['S3_BUCKET']

        r = self.session.get(url, stream=True)
        print(f'-> Download response status: {r.status_code}')
        if r.status_code != 200:
            print(f'-> ERROR: Expected 200, got {r.status_code}')
            print(f'-> Headers: {dict(r.headers)}')
        if r.status_code == 200:
            key = "{s3_bucket}{s3_filename}".format(
                s3_bucket=self.config['UPLOAD_TO_S3']['S3_DIR'],
                s3_filename=remote_filename
            )

            s3_client.upload_fileobj(r.raw,
                Bucket=bucket_name,
                Key=key,
                ExtraArgs={'ContentType': r.headers['content-type'], 'StorageClass': 'GLACIER'}
            )

    def stream_to_gcs(self, url, remote_filename):
        print('-> Streaming to GCS')
        
        if self.config['UPLOAD_TO_GCP']['GCP_SERVICE_ACCOUNT_KEY']:
            client = storage.Client.from_service_account_json(
                self.config['UPLOAD_TO_GCP']['GCP_SERVICE_ACCOUNT_KEY'],
                project=self.config['UPLOAD_TO_GCP']['GCP_PROJECT_ID']
            )
        else:
            client = storage.Client(project=self.config['UPLOAD_TO_GCP']['GCP_PROJECT_ID'])
        
        bucket_name = self.config['UPLOAD_TO_GCP']['GCS_BUCKET']
        bucket = client.bucket(bucket_name)
        
        r = self.session.get(url, stream=True)
        if r.status_code == 200:
            blob_name = "{gcs_dir}{filename}".format(
                gcs_dir=self.config['UPLOAD_TO_GCP']['GCS_DIR'],
                filename=remote_filename
            )
            
            blob = bucket.blob(blob_name)
            blob.content_type = r.headers.get('content-type', 'application/zip')
            
            blob.upload_from_file(r.raw, content_type=blob.content_type)

    def stream_to_azure(self, url, remote_filename):
        print('-> Streaming to Azure Blob Storage')
        
        if self.config['UPLOAD_TO_AZURE']['AZURE_CONNECTION_STRING']:
            blob_service_client = BlobServiceClient.from_connection_string(
                self.config['UPLOAD_TO_AZURE']['AZURE_CONNECTION_STRING']
            )
        else:
            account_url = f"https://{self.config['UPLOAD_TO_AZURE']['AZURE_ACCOUNT_NAME']}.blob.core.windows.net"
            blob_service_client = BlobServiceClient(
                account_url=account_url,
                credential=self.config['UPLOAD_TO_AZURE']['AZURE_ACCOUNT_KEY']
            )
        
        container_name = self.config['UPLOAD_TO_AZURE']['AZURE_CONTAINER']
        
        r = self.session.get(url, stream=True)
        if r.status_code == 200:
            blob_name = "{azure_dir}{filename}".format(
                azure_dir=self.config['UPLOAD_TO_AZURE']['AZURE_DIR'],
                filename=remote_filename
            )
            
            blob_client = blob_service_client.get_blob_client(
                container=container_name,
                blob=blob_name
            )
            
            blob_client.upload_blob(
                r.raw,
                content_type=r.headers.get('content-type', 'application/zip'),
                overwrite=True
            )


def run_post_backup_command(config, backup_path='', backup_type=''):
    """Run the optional trusted post-backup shell command without failing the backup."""
    command = config.get('POST_BACKUP_COMMAND')
    if not command:
        return

    backup_dir = os.path.dirname(backup_path) if backup_path else ''
    backup_filename = os.path.basename(backup_path) if backup_path else ''

    raw_command = command
    try:
        command = command.format(
            backup_path=backup_path,
            backup_filename=backup_filename,
            backup_type=backup_type,
            backup_dir=backup_dir
        )
    except (KeyError, IndexError, ValueError) as e:
        print('-> Warning: POST_BACKUP_COMMAND placeholder substitution failed ({}); running command unchanged.'.format(e))
        command = raw_command

    env = os.environ.copy()
    env['BACKUP_PATH'] = backup_path
    env['BACKUP_FILENAME'] = backup_filename
    env['BACKUP_TYPE'] = backup_type
    env['BACKUP_DIR'] = backup_dir

    print('-> Running POST_BACKUP_COMMAND: {}'.format(command))
    try:
        result = subprocess.run(command, shell=True, capture_output=True, text=True, env=env)
    except Exception as e:
        print('-> Warning: POST_BACKUP_COMMAND "{}" failed to start: {}'.format(command, e))
        return

    if result.stdout:
        print('-> POST_BACKUP_COMMAND stdout:')
        print(result.stdout.rstrip())
    if result.stderr:
        print('-> POST_BACKUP_COMMAND stderr:')
        print(result.stderr.rstrip())
    if result.returncode != 0:
        print('-> Warning: POST_BACKUP_COMMAND exited with code {}'.format(result.returncode))


def is_enabled(value):
    return value is True or (isinstance(value, str) and value.lower() == 'true')


def handle_completed_backup(atlas, config, backup_url, backup_type):
    """Store the completed backup artifact and run the post-backup hook for this run."""
    file_name = atlas.generate_filename(backup_url, backup_type)
    print('-> Generated filename: {}'.format(file_name))

    existing_file = atlas.is_already_downloaded(backup_url)
    if existing_file:
        print('-> Backup with the same UUID already exists locally as "{}". Skipping download and upload.'.format(existing_file))
        return

    backup_handled = False

    # Load Playwright cookies into requests session
    cookie_file = r"C:\AtlassianCloudBackup\jira-backup-py-master\playwright_cookies.json"
    with open(cookie_file, "r") as f:
        playwright_cookies = json.load(f)
    for cookie in playwright_cookies:
        atlas.session.cookies.set(
            cookie["name"],
            cookie["value"],
            domain=cookie.get("domain", "").lstrip("."),
            path=cookie.get("path", "/"),
        )

    atlas.session.auth = None

    if is_enabled(config.get('DOWNLOAD_LOCALLY')):
        atlas.download_file(backup_url, file_name)
        backup_handled = True
        if is_enabled(config.get('UNZIP_BACKUP')):
            atlas.unzip_backup(file_name, backup_type)

    if 'UPLOAD_TO_S3' in config and config['UPLOAD_TO_S3'].get('S3_BUCKET', '') != '':
        atlas.stream_to_s3(backup_url, file_name)
        backup_handled = True

    if 'UPLOAD_TO_GCP' in config and config['UPLOAD_TO_GCP'].get('GCS_BUCKET', '') != '':
        atlas.stream_to_gcs(backup_url, file_name)
        backup_handled = True

    if 'UPLOAD_TO_AZURE' in config and config['UPLOAD_TO_AZURE'].get('AZURE_CONTAINER', '') != '':
        atlas.stream_to_azure(backup_url, file_name)
        backup_handled = True

    if backup_handled:
        if is_enabled(config.get('UNZIP_BACKUP')):
            resolved_backup_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), 'backups', backup_type)
        else:
            resolved_backup_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), 'backups', file_name)

        run_post_backup_command(config, backup_path=resolved_backup_path, backup_type=backup_type)


def setup_scheduled_task(frequency_days=4, time_hour=10, time_minute=0, service_type='jira'):
    script_path = os.path.abspath(__file__)
    script_dir = os.path.dirname(script_path)
    
    system = platform.system().lower()
    
    if system in ['linux', 'darwin']:
        return setup_cron_task(script_path, script_dir, frequency_days, time_hour, time_minute, service_type)
    elif system == 'windows':
        return setup_windows_task(script_path, script_dir, frequency_days, time_hour, time_minute, service_type)
    else:
        raise Exception(f"Unsupported operating system: {system}")


def setup_cron_task(script_path, script_dir, frequency_days, time_hour, time_minute, service_type):
    python_path = sys.executable
    service_flag = '-j' if service_type == 'jira' else '-c'
    
    cron_command = f"{time_minute} {time_hour} */{frequency_days} * * cd {script_dir} && {python_path} {script_path} {service_flag}"
    
    try:
        result = subprocess.run(['crontab', '-l'], capture_output=True, text=True)
        existing_cron = result.stdout if result.returncode == 0 else ""
        
        # Remove only the cron entry for the same service type
        lines = existing_cron.strip().split('\n') if existing_cron.strip() else []
        updated_lines = []
        skip_next = False
        
        for i, line in enumerate(lines):
            if skip_next:
                skip_next = False
                continue
            
            # Check if this is a comment line for jira-backup-py
            if 'jira-backup-py automated backup' in line and f'({service_type})' in line:
                # Check if the next line contains the cron command for this service
                if i + 1 < len(lines) and service_flag in lines[i + 1]:
                    skip_next = True  # Skip both the comment and the command
                    print(f"-> Updating existing {service_type} backup schedule...")
                    continue
            
            updated_lines.append(line)
        
        existing_cron = '\n'.join(updated_lines) + '\n' if updated_lines else ""
        new_cron = existing_cron + f"# jira-backup-py automated backup ({service_type})\n{cron_command}\n"
        
        process = subprocess.Popen(['crontab', '-'], stdin=subprocess.PIPE, text=True)
        process.communicate(input=new_cron)
        
        if process.returncode == 0:
            print(f"-> Successfully scheduled {service_type} backup to run every {frequency_days} days at {time_hour:02d}:{time_minute:02d}")
            return True
        else:
            print("-> Failed to create cron job")
            return False
            
    except Exception as e:
        print(f"-> Error setting up cron job: {e}")
        return False


def setup_windows_task(script_path, script_dir, frequency_days, time_hour, time_minute, service_type):
    python_path = sys.executable
    service_flag = '-j' if service_type == 'jira' else '-c'
    task_name = f"jira-backup-py-{service_type}"
    
    cmd = [
        'schtasks', '/create',
        '/tn', task_name,
        '/sc', 'DAILY',
        '/mo', str(frequency_days),
        '/tr', f'"{python_path}" "{script_path}" {service_flag}',
        '/st', f'{time_hour:02d}:{time_minute:02d}',
        '/f'
    ]
    
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            print(f"-> Successfully scheduled {service_type} backup to run every {frequency_days} days at {time_hour:02d}:{time_minute:02d}")
            return True
        else:
            print(f"-> Failed to create scheduled task: {result.stderr}")
            return False
    except Exception as e:
        print(f"-> Error setting up scheduled task: {e}")
        return False

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('-C', type=str, dest='config_file', default='', help='path to config file')
    parser.add_argument('-w', action='store_true', dest='wizard', help='activate config wizard')
    parser.add_argument('-c', action='store_true', dest='confluence', help='activate confluence backup')
    parser.add_argument('-j', action='store_true', dest='jira', help='activate jira backup')
    parser.add_argument('-p', '--playwright', action='store_true', dest='playwright',
                        help='use Playwright web UI mode instead of REST API (requires: pip install playwright && playwright install chromium)')
    parser.add_argument('-s', '--schedule', action='store_true', dest='schedule', help='setup automated scheduled backup')
    parser.add_argument('--schedule-days', type=int, default=4, help='frequency in days for scheduled backup (default: 4)')
    parser.add_argument('--schedule-time', type=str, default='10:00', help='time for scheduled backup in HH:MM format (default: 10:00)')
    parser.add_argument('--schedule-service', type=str, choices=['jira', 'confluence'], default='jira', help='service type for scheduled backup (default: jira)')
    args = parser.parse_args()
    # print('debug command-line: {}'.format(args))
    
    if args.wizard:
        wizard.create_config()
    
    if args.schedule:
        try:
            time_parts = args.schedule_time.split(':')
            hour = int(time_parts[0])
            minute = int(time_parts[1]) if len(time_parts) > 1 else 0
            
            if not (0 <= hour <= 23) or not (0 <= minute <= 59):
                raise ValueError("Invalid time format")
                
            setup_scheduled_task(
                frequency_days=args.schedule_days,
                time_hour=hour,
                time_minute=minute,
                service_type=args.schedule_service
            )
            print("-> Scheduled task setup completed")
            exit(0)
        except ValueError as e:
            print(f"-> Error: Invalid time format. Use HH:MM format (e.g., 10:30)")
            exit(1)
        except Exception as e:
            print(f"-> Error setting up scheduled task: {e}")
            exit(1)
    
    config = read_config(args.config_file)

    if config['HOST_URL'] == 'something.atlassian.net':
        raise ValueError('You forgot to edit config.yaml or to run the backup script with "-w" flag')

    print('-> Starting {} backup on {}; include attachments: {}'.format(
        'confluence' if args.confluence else 'jira',
        time.strftime('%Y-%m-%d %H:%M:%S'),
        config['INCLUDE_ATTACHMENTS']))

    use_playwright = args.playwright or config.get('USE_PLAYWRIGHT', False)
    if use_playwright:
        from playwright_backup import PlaywrightAtlassian
        atlass = PlaywrightAtlassian(config)
        print('-> Using Playwright web UI mode')
    else:
        atlass = Atlassian(config)
    
    backup_type = 'confluence' if args.confluence else 'jira'
    try:
        if args.confluence:
            backup_url = atlass.create_confluence_backup()
        else:
            backup_url = atlass.create_jira_backup()
    except RuntimeError as e:
        print(f'-> Backup failed: {e}')
        exit(1)

    print('-> Backup URL: {}'.format(backup_url))
    handle_completed_backup(atlass, config, backup_url, backup_type)
