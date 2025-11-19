import click
import os
import sys
import time
import json
import requests # Added for Slack integration
from io import StringIO
from dataclasses import dataclass
from enum import Enum
from typing import Optional, List, Dict, Any
from dotenv import dotenv_values, load_dotenv

import boto3
from dotenv import dotenv_values, load_dotenv

load_dotenv()

# --- Configuration ---
SLACK_WEBHOOK_URL = os.getenv('SLACK_WEBHOOK_URL')

class Environment(Enum):
    DEVELOPMENT = 'development'
    STAGING = 'staging'


@dataclass
class EnvFile:
    environment: Environment
    file_path: str
    aws_instance_id: str
    aws_region: str


class Service(Enum):
    WALLET_SERVICE = 'wallet-service'
    USER_MGT_SERVICE = 'user-mgt-service'


SERVICE_ENV_FILES = {
    Service.WALLET_SERVICE: [
        EnvFile(
            environment=Environment.DEVELOPMENT,
            file_path='/home/ubuntu/app/.env',
            aws_instance_id='i-02a10fc4eeb44394a',
            aws_region='us-west-2'
        ),
        EnvFile(
            environment=Environment.STAGING,
            file_path='/home/ubuntu/app/.env',
            aws_instance_id='i-02a10fc4eeb44394a',
            aws_region='us-west-2'
        ),
    ],
    Service.USER_MGT_SERVICE: [
        EnvFile(
            environment=Environment.DEVELOPMENT,
            file_path='/home/ubuntu/User-Mgt-Service/variables.env',
            aws_instance_id='i-02a10fc4eeb44394a',
            aws_region='us-west-2'
        ),
        EnvFile(
            environment=Environment.STAGING,
            file_path='/home/ubuntu/User-Mgt-Service/variables.env',
            aws_instance_id='i-02a10fc4eeb44394a',
            aws_region='us-west-2'
        ),
    ]
}


# --- Utility Functions ---

def send_slack_notification(message: str, success: bool = True):
    """Sends a notification message to Slack using the Webhook URL."""
    if not SLACK_WEBHOOK_URL:
        click.echo("Warning: SLACK_WEBHOOK_URL not set. Skipping Slack notification.", err=True)
        return
    
    status_emoji = ":white_check_mark:" if success else ":x:"
    color = "good" if success else "danger"
    
    # Using the 'attachments' format for better visibility
    payload = {
        "text": f"{status_emoji} *ENV Manager Alert* {status_emoji}",
        "attachments": [
            {
                "fallback": message.replace('*', '').replace('\n', ' | '),
                "color": color,
                "text": message,
                "ts": int(time.time())
            }
        ]
    }
    
    try:
        response = requests.post(
            SLACK_WEBHOOK_URL, 
            data=json.dumps(payload),
            headers={'Content-Type': 'application/json'}
        )
        response.raise_for_status() # Raise HTTPError for bad responses (4xx or 5xx)
    except requests.exceptions.RequestException as e:
        click.echo(f"Error sending Slack notification: {e}", err=True)
        

def env_string_to_dict(env_string: str) -> dict:
    """Convert environment string to dictionary"""
    env_stream = StringIO(env_string)
    # Filter out None values that dotenv_values might return for empty files or lines
    return {k: v for k, v in dotenv_values(stream=env_stream).items() if v is not None}


def dict_to_env_string(env_dict: dict) -> str:
    """Convert dictionary to environment string"""
    # Ensure keys are sorted for deterministic file content, which is good practice
    lines = [f"{key}={value}" for key, value in sorted(env_dict.items())]
    return "\n".join(lines)


def get_aws_credentials():
    """Get AWS credentials from environment variables"""
    access_key = os.getenv('AWS_ACCESS_KEY_ID')
    secret_key = os.getenv('AWS_SECRET_ACCESS_KEY')
    
    if not access_key or not secret_key:
        click.echo("Error: AWS credentials not found in environment variables.", err=True)
        click.echo("Please set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY environment variables.", err=True)
        sys.exit(1)
    
    return access_key, secret_key


def get_env_files(service_enum: Service, environment: Optional[str]) -> List[EnvFile]:
    """Get environment files based on service and optional environment filter"""
    env_files = SERVICE_ENV_FILES.get(service_enum, [])
    
    if environment:
        try:
            env_enum = Environment(environment)
            env_files = [ef for ef in env_files if ef.environment == env_enum]
        except ValueError:
            click.echo(f"Error: Invalid environment '{environment}'.", err=True)
            sys.exit(1)
    
    return env_files


# --- SSM Client ---

class SSMClient:
    """Wrapper for AWS SSM operations"""
    
    def __init__(self, access_key_id: str, secret_access_key: str, region: str):
        self.client = boto3.client(
            'ssm',
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region
        )
    
    def wait_for_command(self, command_id: str, instance_id: str, timeout: int = 30) -> Dict[str, Any]:
        """Wait for SSM command to complete and return output"""
        start_time = time.time()
        
        while time.time() - start_time < timeout:
            try:
                response = self.client.get_command_invocation(
                    CommandId=command_id,
                    InstanceId=instance_id
                )
                
                status = response['Status']
                
                if status == 'Success':
                    return {
                        'success': True,
                        'stdout': response.get('StandardOutputContent', '').strip(),
                        'stderr': response.get('StandardErrorContent', '').strip()
                    }
                elif status in ['Failed', 'Cancelled', 'TimedOut']:
                    return {
                        'success': False,
                        'stdout': response.get('StandardOutputContent', '').strip(),
                        'stderr': response.get('StandardErrorContent', '').strip(),
                        'status': status
                    }
                
                time.sleep(2)
                
            except Exception as e:
                click.echo(f"Error checking command status: {e}", err=True)
                time.sleep(2)
        
        return {
            'success': False,
            'error': 'Command timed out'
        }
    
    def read_file(self, file_path: str, instance_id: str) -> Optional[str]:
        """Read contents of a file on EC2 instance"""
        try:
            response = self.client.send_command(
                InstanceIds=[instance_id],
                DocumentName='AWS-RunShellScript',
                Parameters={
                    'commands': [f'cat {file_path}']
                }
            )
            
            command_id = response['Command']['CommandId']
            result = self.wait_for_command(command_id, instance_id)
            
            if result['success']:
                return result['stdout']
            else:
                click.echo(f"Failed to read file: {result.get('stderr', result.get('error', 'Unknown error'))}", err=True)
                return None
                
        except Exception as e:
            click.echo(f"Error reading file: {e}", err=True)
            return None
    
    def write_file(self, file_path: str, content: str, instance_id: str) -> bool:
        """Write content to a file on EC2 instance"""
        try:
            # Escape single quotes in content to safely inject into the shell command
            content = content.replace("'", "'\"'\"'")
            # Use 'printf' to avoid issues with standard 'echo' and multiline strings/escapes
            command = f"printf '%s' '{content}' > {file_path}"
            
            response = self.client.send_command(
                InstanceIds=[instance_id],
                DocumentName='AWS-RunShellScript',
                Parameters={
                    'commands': [command]
                }
            )
            
            command_id = response['Command']['CommandId']
            result = self.wait_for_command(command_id, instance_id)
            
            if result['success']:
                return True
            else:
                click.echo(f"Failed to write file: {result.get('stderr', result.get('error', 'Unknown error'))}", err=True)
                return False
                
        except Exception as e:
            click.echo(f"Error writing file: {e}", err=True)
            return False


# --- CLI Commands (Read and List remain the same) ---

@click.group()
def cli():
    """Environment Variable Manager CLI
    
    Manage environment variables across services and environments using AWS SSM.
    """
    pass


@cli.command()
@click.option('--service', '-s', required=True, type=click.Choice([s.value for s in Service]), help='Service name')
@click.option('--environment', '-e', type=click.Choice([e.value for e in Environment]), help='Environment (optional, defaults to all)')
@click.option('--key', '-k', required=True, help='Environment variable key to read')
def read(service: str, environment: Optional[str], key: str):
    """Read an environment variable from a service"""
    # ... (read logic remains unchanged)
    access_key, secret_key = get_aws_credentials()
    
    try:
        service_enum = Service(service)
    except ValueError:
        click.echo(f"Error: Invalid service '{service}'.", err=True)
        sys.exit(1)

    env_files = get_env_files(service_enum, environment)
    
    if not env_files:
        click.echo(f"Error: No configuration found for {service}" + (f" in {environment}" if environment else ""), err=True)
        sys.exit(1)
    
    found = False
    for env_file in env_files:
        ssm = SSMClient(access_key, secret_key, env_file.aws_region)
        content = ssm.read_file(env_file.file_path, env_file.aws_instance_id)
        
        if content is None:
            click.echo(f"Error: Could not read file from {service} ({env_file.environment.value})", err=True)
            continue
        
        env_dict = env_string_to_dict(content)
        
        if key in env_dict:
            click.echo(f"{env_file.environment.value}: {key}={env_dict[key]}")
            found = True
        else:
            click.echo(f"{env_file.environment.value}: Key '{key}' not found", err=True)
    
    if not found:
        sys.exit(1)


# --- Update Command (Modified with Slack Alert) ---

@cli.command()
@click.option('--service', '-s', required=True, type=click.Choice([s.value for s in Service]), help='Service name')
@click.option('--environment', '-e', type=click.Choice([e.value for e in Environment]), help='Environment (optional, defaults to all)')
@click.option('--key', '-k', multiple=True, help='Environment variable key (can be used multiple times)')
@click.option('--value', '-v', multiple=True, help='Environment variable value (must match order of keys)')
@click.option('--pair', '-p', multiple=True, help='Key-value pair in format KEY=VALUE (can be used multiple times)')
def update(service: str, environment: Optional[str], key: tuple, value: tuple, pair: tuple):
    """Update or create environment variable(s)"""
    access_key, secret_key = get_aws_credentials()
    
    # Parse input into key-value pairs
    updates = {}
    
    for p in pair:
        if '=' not in p:
            click.echo(f"Error: Invalid pair format '{p}'. Expected KEY=VALUE", err=True)
            sys.exit(1)
        k, v = p.split('=', 1)
        updates[k.strip()] = v.strip()
    
    if len(key) != len(value):
        click.echo("Error: Number of --key options must match number of --value options", err=True)
        sys.exit(1)
    
    for k, v in zip(key, value):
        updates[k] = v
    
    if not updates:
        click.echo("Error: No variables to update. Use --key/--value or --pair options.", err=True)
        sys.exit(1)
    
    try:
        service_enum = Service(service)
    except ValueError:
        click.echo(f"Error: Invalid service '{service}'.", err=True)
        sys.exit(1)

    env_files = get_env_files(service_enum, environment)
    
    if not env_files:
        click.echo(f"Error: No configuration found for {service}" + (f" in {environment}" if environment else ""), err=True)
        sys.exit(1)
    
    click.echo(f"\n{'='*60}")
    click.echo(f"Updating {len(updates)} variable(s) in {service}")
    click.echo(f"{'='*60}\n")
    
    all_success = True
    for env_file in env_files:
        ssm = SSMClient(access_key, secret_key, env_file.aws_region)
        content = ssm.read_file(env_file.file_path, env_file.aws_instance_id)
        
        if content is None:
            click.echo(f"✗ {env_file.environment.value}: Could not read file", err=True)
            all_success = False
            send_slack_notification(
                f":warning: Failed to *read* ENV file in *{env_file.environment.value.upper()}* for *{service_enum.value}* at `{env_file.file_path}`.", 
                success=False
            )
            continue
        
        env_dict = env_string_to_dict(content)
        changes = []
        
        for key, value in updates.items():
            old_value = env_dict.get(key)
            # Only track if the value is actually changing or if it's a new key
            if old_value != value:
                env_dict[key] = value
                changes.append((key, old_value, value))

        # If no values actually changed, skip write and alert
        if not changes:
            click.echo(f"~ {env_file.environment.value}: No actual changes detected for specified keys.")
            continue
        
        new_content = dict_to_env_string(env_dict)
        success_write = ssm.write_file(env_file.file_path, new_content, env_file.aws_instance_id)
        
        if success_write:
            click.echo(f"✓ {env_file.environment.value}:")
            
            # Prepare Slack message content
            user = os.getenv('USER', 'A user') # Get the current user
            slack_lines = [
                f":gear: *{user}* ran an *UPDATE* operation.",
                f"*{env_file.environment.value.upper()}* ENV for *{service_enum.value}* at `{env_file.file_path}` was modified on instance `{env_file.aws_instance_id}`."
            ]
            
            for key, old_value, new_value in changes:
                if old_value is not None:
                    # Variable was updated
                    click.echo(f"  Variable: {key} (Updated)")
                    click.echo(f"  Previous: {old_value}")
                    click.echo(f"  New:      {new_value}")
                    slack_lines.append(f"• *Updated* key `{key}`: `***` -> `***` (See logs for full values)")
                else:
                    # Variable was created/appended
                    click.echo(f"  Variable: {key} (Created/Appended)")
                    click.echo(f"  Value:    {new_value}")
                    slack_lines.append(f"• *Created* key `{key}` with value `***` (See logs for full value)")
                click.echo()
            
            # NOTE: Masking new_value in Slack for security
            send_slack_notification("\n".join(slack_lines), success=True)
            
        else:
            click.echo(f"✗ {env_file.environment.value}: Failed to write file", err=True)
            all_success = False
            send_slack_notification(
                f":x: Failed to *WRITE* changes to ENV file in *{env_file.environment.value.upper()}* for *{service_enum.value}*.", 
                success=False
            )
    
    click.echo(f"{'='*60}\n")
    
    if not all_success:
        sys.exit(1)


# --- Delete Command (Modified with Slack Alert) ---

@cli.command()
@click.option('--service', '-s', required=True, type=click.Choice([s.value for s in Service]), help='Service name')
@click.option('--environment', '-e', type=click.Choice([e.value for e in Environment]), help='Environment (optional, defaults to all)')
@click.option('--key', '-k', multiple=True, help='Environment variable key to delete (can be used multiple times)')
@click.confirmation_option(prompt='Are you sure you want to delete these variable(s)?')
def delete(service: str, environment: Optional[str], key: tuple):
    """Delete environment variable(s)"""
    access_key, secret_key = get_aws_credentials()
    
    if not key:
        click.echo("Error: No keys specified. Use --key option one or more times.", err=True)
        sys.exit(1)
    
    try:
        service_enum = Service(service)
    except ValueError:
        click.echo(f"Error: Invalid service '{service}'.", err=True)
        sys.exit(1)

    env_files = get_env_files(service_enum, environment)
    
    if not env_files:
        click.echo(f"Error: No configuration found for {service}" + (f" in {environment}" if environment else ""), err=True)
        sys.exit(1)
    
    click.echo(f"\n{'='*60}")
    click.echo(f"Deleting {len(key)} variable(s) from {service}")
    click.echo(f"{'='*60}\n")
    
    all_success = True
    for env_file in env_files:
        ssm = SSMClient(access_key, secret_key, env_file.aws_region)
        content = ssm.read_file(env_file.file_path, env_file.aws_instance_id)
        
        if content is None:
            click.echo(f"✗ {env_file.environment.value}: Could not read file", err=True)
            all_success = False
            send_slack_notification(
                f":warning: Failed to *read* ENV file in *{env_file.environment.value.upper()}* for *{service_enum.value}* at `{env_file.file_path}`.", 
                success=False
            )
            continue
        
        env_dict = env_string_to_dict(content)
        deletions = []
        not_found = []
        
        for k in key:
            if k in env_dict:
                old_value = env_dict[k]
                del env_dict[k]
                deletions.append((k, old_value))
            else:
                not_found.append(k)
        
        if not deletions and not_found:
            click.echo(f"~ {env_file.environment.value}: None of the specified keys were found to delete.")
            continue
        
        new_content = dict_to_env_string(env_dict)
        success_write = ssm.write_file(env_file.file_path, new_content, env_file.aws_instance_id)

        if success_write:
            click.echo(f"✓ {env_file.environment.value}:")
            
            # Prepare Slack message content
            user = os.getenv('USER', 'A user')
            slack_lines = [
                f":fire: *{user}* ran a *DELETE* operation.",
                f"*{env_file.environment.value.upper()}* ENV for *{service_enum.value}* at `{env_file.file_path}` was modified on instance `{env_file.aws_instance_id}`."
            ]
            
            for k, old_value in deletions:
                click.echo(f"  Variable: {k} (Successfully removed)")
                click.echo(f"  Deleted:  {old_value}")
                slack_lines.append(f"• *Deleted* key `{k}` (was: `***`)")
                click.echo()
            if not_found:
                click.echo(f"  Not found: {', '.join(not_found)}")
                slack_lines.append(f"• *Keys Not Found*: {', '.join(not_found)}")
                click.echo()

            # NOTE: Masking old_value in Slack for security
            send_slack_notification("\n".join(slack_lines), success=True)
            
        else:
            click.echo(f"✗ {env_file.environment.value}: Failed to write file", err=True)
            all_success = False
            send_slack_notification(
                f":x: Failed to *WRITE* changes after deletion in *{env_file.environment.value.upper()}* for *{service_enum.value}*.", 
                success=False
            )
    
    click.echo(f"{'='*60}\n")
    
    if not all_success:
        sys.exit(1)


@cli.command()
@click.option('--service', '-s', required=True, type=click.Choice([s.value for s in Service]), help='Service name')
@click.option('--environment', '-e', type=click.Choice([e.value for e in Environment]), help='Environment (optional, defaults to all)')
def list(service: str, environment: Optional[str]):
    """List all environment variables for a service"""
    # ... (list logic remains unchanged)
    access_key, secret_key = get_aws_credentials()
    
    try:
        service_enum = Service(service)
    except ValueError:
        click.echo(f"Error: Invalid service '{service}'.", err=True)
        sys.exit(1)

    env_files = get_env_files(service_enum, environment)
    
    if not env_files:
        click.echo(f"Error: No configuration found for {service}" + (f" in {environment}" if environment else ""), err=True)
        sys.exit(1)
    
    for env_file in env_files:
        ssm = SSMClient(access_key, secret_key, env_file.aws_region)
        content = ssm.read_file(env_file.file_path, env_file.aws_instance_id)
        
        if content is None:
            click.echo(f"Error: Could not read file from {service} ({env_file.environment.value})", err=True)
            continue
        
        env_dict = env_string_to_dict(content)
        
        click.echo(f"\n{service} ({env_file.environment.value}) - {len(env_dict)} variables:\n")
        
        for key, value in sorted(env_dict.items()):
            click.echo(f"  {key}={value}")
        
        click.echo()


if __name__ == '__main__':
    cli()