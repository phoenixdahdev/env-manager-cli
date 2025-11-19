from dotenv import load_dotenv
import boto3
from enum import Enum
from dataclasses import dataclass
from typing import Optional, Dict, List, Union, Any
import base64
import requests
import json
import time
import sys
import os
import click

load_dotenv()

SLACK_WEBHOOK_URL = os.getenv('SLACK_WEBHOOK_URL')


class Environment(Enum):
    PROD = 'prod'


@dataclass
class EcsProdConfig:
    service_name: str
    cluster_name: str
    secret_base_path: str
    aws_region: str
    environment: Environment = Environment.PROD


class Service(Enum):
    WALLET_SERVICE = 'wallet-service'
    USER_MGT_SERVICE = 'user-mgt-service'


PROD_CONFIGS: Dict[Service, EcsProdConfig] = {
    Service.WALLET_SERVICE: EcsProdConfig(
        service_name='wallet-service-prod',
        cluster_name='prod-cluster-a',
        secret_base_path='prod/payment/',
        aws_region='us-west-2'
    ),
    Service.USER_MGT_SERVICE: EcsProdConfig(
        service_name='user-mgt-service-prod',
        cluster_name='prod-cluster-a',
        secret_base_path='prod/user-mgt/',
        aws_region='us-west-2'
    ),
}


def get_aws_credentials():
    access_key = os.getenv('AWS_ACCESS_KEY_ID')
    secret_key = os.getenv('AWS_SECRET_ACCESS_KEY')

    if not access_key or not secret_key:
        click.echo(
            "Error: AWS credentials not found in environment variables.", err=True)
        click.echo(
            "Please set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY environment variables.", err=True)
        sys.exit(1)

    return access_key, secret_key


def send_slack_notification(message: str, success: bool = True):
    if not SLACK_WEBHOOK_URL:
        click.echo(
            "Warning: SLACK_WEBHOOK_URL not set. Skipping Slack notification.", err=True)
        return

    status_emoji = ":white_check_mark:" if success else ":x:"
    color = "good" if success else "danger"

    payload = {
        "text": f"{status_emoji} *PROD ENV ALERT* {status_emoji}",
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
        requests.post(
            SLACK_WEBHOOK_URL,
            data=json.dumps(payload),
            headers={'Content-Type': 'application/json'}
        ).raise_for_status()
    except requests.exceptions.RequestException as e:
        click.echo(f"Error sending Slack notification: {e}", err=True)


class SecretsManagerClient:

    def __init__(self, access_key_id: str, secret_access_key: str, region: str):
        self.client = boto3.client(
            'secretsmanager',
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region
        )

    def get_secret_value(self, secret_name: str) -> Optional[str]:
        try:
            response = self.client.get_secret_value(SecretId=secret_name)

            if 'SecretString' in response:
                return response['SecretString']
            elif 'SecretBinary' in response:
                return base64.b64decode(response['SecretBinary']).decode('utf-8')
            return None

        except self.client.exceptions.ResourceNotFoundException:
            click.echo(f"Error: Secret '{secret_name}' not found.", err=True)
            return None
        except Exception as e:
            click.echo(
                f"Error retrieving secret '{secret_name}': {e}", err=True)
            return None

    def update_secret_value(self, secret_name: str, new_value: str) -> bool:
        try:
            self.client.put_secret_value(
                SecretId=secret_name,
                SecretString=new_value
            )
            return True
        except Exception as e:
            click.echo(f"Error updating secret '{secret_name}': {e}", err=True)
            return False

    def list_secrets(self, prefix: str) -> List[Dict[str, Any]]:
        try:
            secrets = []
            paginator = self.client.get_paginator('list_secrets')

            for page in paginator.paginate():
                for secret in page['SecretList']:
                    secret_name = secret['Name']
                    if secret_name.startswith(prefix):
                        secrets.append({
                            'name': secret_name,
                            'key': secret_name.replace(prefix, ''),
                            'last_changed': secret.get('LastChangedDate'),
                            'description': secret.get('Description', '')
                        })

            return secrets
        except Exception as e:
            click.echo(f"Error listing secrets: {e}", err=True)
            return []

    def delete_secret(self, secret_name: str, force_delete: bool = False) -> bool:
        try:
            if force_delete:
                self.client.delete_secret(
                    SecretId=secret_name,
                    ForceDeleteWithoutRecovery=True
                )
            else:
                self.client.delete_secret(
                    SecretId=secret_name,
                    RecoveryWindowInDays=7
                )
            return True
        except self.client.exceptions.ResourceNotFoundException:
            click.echo(f"Error: Secret '{secret_name}' not found.", err=True)
            return False
        except Exception as e:
            click.echo(f"Error deleting secret '{secret_name}': {e}", err=True)
            return False


class EcsClient:
    def __init__(self, access_key_id: str, secret_access_key: str, region: str):
        self.client = boto3.client(
            'ecs',
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name=region
        )

    def update_task_definition(self, cluster_name: str, service_name: str) -> Optional[str]:
        try:
            desc_service = self.client.describe_services(
                cluster=cluster_name,
                services=[service_name]
            )
            current_td_arn = desc_service['services'][0]['taskDefinition']

            desc_td = self.client.describe_task_definition(
                taskDefinition=current_td_arn)
            td_json = desc_td['taskDefinition']

            for key in ['taskDefinitionArn', 'revision', 'status', 'requiresAttributes', 'compatibilities', 'registeredAt', 'deregisteredAt']:
                td_json.pop(key, None)

            register_response = self.client.register_task_definition(**td_json)
            new_td_arn = register_response['taskDefinition']['taskDefinitionArn']

            self.client.update_service(
                cluster=cluster_name,
                service=service_name,
                taskDefinition=new_td_arn,
            )

            return new_td_arn

        except Exception as e:
            click.echo(
                f"Error updating ECS Task Definition for {service_name}: {e}", err=True)
            return None


@click.group()
def cli():
    pass


@cli.command()
@click.option('--service', '-s', required=True, type=click.Choice([s.value for s in Service]), help='Target service name')
@click.option('--key', '-k', required=True, help='Secret key to read')
def read(service: str, key: str):
    access_key, secret_key = get_aws_credentials()

    try:
        config = PROD_CONFIGS[Service(service)]
    except KeyError:
        click.echo(
            f"Error: No PROD configuration found for service '{service}'.", err=True)
        sys.exit(1)

    secret_full_name = f"{config.secret_base_path}{key}"

    secrets_client = SecretsManagerClient(
        access_key, secret_key, config.aws_region)
    secret_value = secrets_client.get_secret_value(secret_full_name)

    if secret_value is None:
        sys.exit(1)

    click.echo(f"PROD ({secret_full_name}): {key}={secret_value}")


@cli.command()
@click.option('--service', '-s', required=True, type=click.Choice([s.value for s in Service]), help='Target service name')
def list(service: str):
    access_key, secret_key = get_aws_credentials()

    try:
        config = PROD_CONFIGS[Service(service)]
    except KeyError:
        click.echo(
            f"Error: No PROD configuration found for service '{service}'.", err=True)
        sys.exit(1)

    secrets_client = SecretsManagerClient(
        access_key, secret_key, config.aws_region)

    click.echo(f"\nFetching secrets for {config.service_name}...")
    click.echo(f"Secret base path: {config.secret_base_path}\n")

    secrets = secrets_client.list_secrets(config.secret_base_path)

    if not secrets:
        click.echo("No secrets found for this service.")
        return

    click.echo(f"Found {len(secrets)} secret(s):\n")
    click.echo(f"{'KEY':<30} {'LAST CHANGED':<25} {'SECRET NAME'}")
    click.echo("-" * 80)

    for secret in sorted(secrets, key=lambda x: x['key']):
        last_changed = secret['last_changed'].strftime('%Y-%m-%d %H:%M:%S') if secret['last_changed'] else 'N/A'
        click.echo(f"{secret['key']:<30} {last_changed:<25} {secret['name']}")

    click.echo()


@cli.command()
@click.option('--service', '-s', required=True, type=click.Choice([s.value for s in Service]), help='Target service name')
@click.option('--key', '-k', multiple=True, help='Secret key (can be used multiple times)')
@click.option('--value', '-v', multiple=True, help='Secret value (must match order of keys)')
@click.option('--pair', '-p', multiple=True, help='Key-value pair in format KEY=VALUE (can be used multiple times)')
@click.confirmation_option(prompt='WARNING: Are you sure you want to update PROD secrets and Task Definition?')
def update(service: str, key: tuple, value: tuple, pair: tuple):
    access_key, secret_key = get_aws_credentials()

    updates = {}
    for p in pair:
        if '=' not in p:
            click.echo(
                f"Error: Invalid pair format '{p}'. Expected KEY=VALUE", err=True)
            sys.exit(1)
        k, v = p.split('=', 1)
        updates[k.strip()] = v.strip()

    if len(key) != len(value):
        click.echo(
            "Error: Number of --key options must match number of --value options", err=True)
        sys.exit(1)

    for k, v in zip(key, value):
        updates[k] = v

    if not updates:
        click.echo(
            "Error: No variables to update. Use --key/--value or --pair options.", err=True)
        sys.exit(1)

    try:
        config = PROD_CONFIGS[Service(service)]
    except KeyError:
        click.echo(
            f"Error: No PROD configuration found for service '{service}'.", err=True)
        sys.exit(1)

    secrets_client = SecretsManagerClient(
        access_key, secret_key, config.aws_region)
    ecs_client = EcsClient(access_key, secret_key, config.aws_region)

    click.echo(f"\n{'='*60}")
    click.echo(f"PROD Update Sequence Started for {config.service_name}")
    click.echo(f"Base Secret Path: {config.secret_base_path}")
    click.echo(f"{'='*60}\n")

    changes_made = []

    click.echo(f"1/2: Updating {len(updates)} secret(s) in Secrets Manager...")

    for k, new_v in updates.items():
        secret_full_name = f"{config.secret_base_path}{k}"

        old_v = secrets_client.get_secret_value(secret_full_name)

        write_success = secrets_client.update_secret_value(
            secret_full_name, new_v)

        if write_success:
            action = "Updated" if old_v is not None else "Created"
            changes_made.append((k, action, secret_full_name))
            click.echo(f"  ✓ {k} ({action}) in {secret_full_name}")
        else:
            click.echo(
                f"  ✗ Failed to update secret {secret_full_name}. Aborting.", err=True)
            send_slack_notification(
                f"✗ Failed to update secret *{secret_full_name}* for *{config.service_name}*.", success=False)
            sys.exit(1)

    if not changes_made:
        click.echo(
            "~ No secrets were actually updated (values were unchanged or keys not found). Aborting Task Definition registration.")
        sys.exit(0)

    click.echo("\n2/2: Registering new ECS Task Definition revision...")
    new_td_arn = ecs_client.update_task_definition(
        config.cluster_name,
        config.service_name
    )

    if new_td_arn:
        click.echo(
            "✓ New Task Definition registered and service reference updated.")

        user = os.getenv('USER', 'A user')
        slack_lines = [
            f":warning: *{user}* ran a PROD *CONFIG UPDATE* operation.",
            f"*{config.service_name}* configuration updated. :lock: *{len(changes_made)} individual secret(s) modified.*"
        ]

        for k, action, secret_name in changes_made:
            slack_lines.append(
                f"• *{action}* key `{k}` (Secret: `{secret_name.split('/')[-1]}`)")

        slack_lines.append(
            f"\n:scroll: **New Task Def:** `{new_td_arn.split('/')[-1]}`")
        slack_lines.append(
            ":hand: *Deployment is manual.* Rollout using ECS console or specific deployment tool.")

        send_slack_notification("\n".join(slack_lines), success=True)
    else:
        click.echo(
            "✗ Task Definition update failed. Please manually review ECS/Secrets Manager.", err=True)
        send_slack_notification(
            f"✗ Secrets updated but *Task Def update failed* for *{config.service_name}*.",
            success=False
        )
        sys.exit(1)

    click.echo(f"{'='*60}\n")
    click.echo(
        "✨ SUCCESS: Secrets and Task Definition are ready. Manual deployment required.")


@cli.command()
@click.option('--service', '-s', required=True, type=click.Choice([s.value for s in Service]), help='Target service name')
@click.option('--key', '-k', multiple=True, required=True, help='Secret key to delete (can be used multiple times)')
@click.option('--force', is_flag=True, help='Force delete without 7-day recovery window')
@click.confirmation_option(prompt='WARNING: Are you sure you want to delete PROD secrets and update Task Definition?')
def delete(service: str, key: tuple, force: bool):
    access_key, secret_key = get_aws_credentials()

    if not key:
        click.echo(
            "Error: No keys specified. Use --key option one or more times.", err=True)
        sys.exit(1)

    try:
        config = PROD_CONFIGS[Service(service)]
    except KeyError:
        click.echo(
            f"Error: No PROD configuration found for service '{service}'.", err=True)
        sys.exit(1)

    secrets_client = SecretsManagerClient(
        access_key, secret_key, config.aws_region)
    ecs_client = EcsClient(access_key, secret_key, config.aws_region)

    click.echo(f"\n{'='*60}")
    click.echo(f"PROD Delete Sequence Started for {config.service_name}")
    click.echo(f"Base Secret Path: {config.secret_base_path}")
    if force:
        click.echo("⚠️  FORCE DELETE MODE: Secrets will be deleted immediately without recovery window")
    else:
        click.echo("🔄 SOFT DELETE MODE: Secrets will have 7-day recovery window")
    click.echo(f"{'='*60}\n")

    deletions = []
    not_found = []

    click.echo(f"1/2: Deleting {len(key)} secret(s) from Secrets Manager...")

    for k in key:
        secret_full_name = f"{config.secret_base_path}{k}"

        old_value = secrets_client.get_secret_value(secret_full_name)

        if old_value is None:
            not_found.append(k)
            click.echo(f"  ~ {k} (Not found in {secret_full_name})")
            continue

        delete_success = secrets_client.delete_secret(secret_full_name, force_delete=force)

        if delete_success:
            deletions.append((k, secret_full_name))
            delete_mode = "Force deleted" if force else "Scheduled for deletion"
            click.echo(f"  ✓ {k} ({delete_mode})")
        else:
            click.echo(
                f"  ✗ Failed to delete secret {secret_full_name}. Aborting.", err=True)
            send_slack_notification(
                f"✗ Failed to delete secret *{secret_full_name}* for *{config.service_name}*.", success=False)
            sys.exit(1)

    if not deletions:
        click.echo(
            "~ No secrets were deleted (keys not found). Aborting Task Definition registration.")
        sys.exit(0)

    click.echo("\n2/2: Registering new ECS Task Definition revision...")
    new_td_arn = ecs_client.update_task_definition(
        config.cluster_name,
        config.service_name
    )

    if new_td_arn:
        click.echo(
            "✓ New Task Definition registered and service reference updated.")

        user = os.getenv('USER', 'A user')
        delete_mode_text = "FORCE DELETED" if force else "DELETED (7-day recovery)"
        slack_lines = [
            f":fire: *{user}* ran a PROD *SECRET DELETE* operation.",
            f"*{config.service_name}* configuration updated. :lock: *{len(deletions)} secret(s) {delete_mode_text}.*"
        ]

        for k, secret_name in deletions:
            slack_lines.append(
                f"• *Deleted* key `{k}` (Secret: `{secret_name.split('/')[-1]}`)")

        if not_found:
            slack_lines.append(f"\n:grey_question: *Keys not found:* {', '.join(f'`{k}`' for k in not_found)}")

        slack_lines.append(
            f"\n:scroll: **New Task Def:** `{new_td_arn.split('/')[-1]}`")
        slack_lines.append(
            ":hand: *Deployment is manual.* Rollout using ECS console or specific deployment tool.")

        if not force:
            slack_lines.append(
                "\n:recycle: *Recovery available for 7 days* using AWS Secrets Manager console.")

        send_slack_notification("\n".join(slack_lines), success=True)
    else:
        click.echo(
            "✗ Task Definition update failed. Please manually review ECS/Secrets Manager.", err=True)
        send_slack_notification(
            f"✗ Secrets deleted but *Task Def update failed* for *{config.service_name}*.",
            success=False
        )
        sys.exit(1)

    click.echo(f"{'='*60}\n")

    if force:
        click.echo(
            "✨ SUCCESS: Secrets permanently deleted and Task Definition updated. Manual deployment required.")
    else:
        click.echo(
            "✨ SUCCESS: Secrets scheduled for deletion and Task Definition updated. Manual deployment required.")


if __name__ == '__main__':
    cli()
