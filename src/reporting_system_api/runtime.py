"""Azure adapters and the leased command dispatcher used by the API process."""

import json
import logging
import os
import re
from contextlib import ExitStack, contextmanager
from threading import Event, Thread

from azure.core.exceptions import ResourceNotFoundError
from azure.identity import ManagedIdentityCredential
from azure.mgmt.appcontainers import ContainerAppsAPIClient
from azure.mgmt.appcontainers.models import JobExecutionTemplate
from azure.storage.blob import ContainerClient
from pymongo import MongoClient

from .auth import Access
from .catalog import Catalog
from .commands import Commands, InvalidInput

LOG = logging.getLogger(__name__)


class Manifests:
    def __init__(self, container):
        self.container = container

    def __call__(self, spec, replacement):
        if replacement is not None:
            if not re.fullmatch("[0-9a-f]{64}", replacement):
                raise InvalidInput("Replacement must identify a manifest by SHA-256")
            path = f"manifests/by-sha256/{replacement}.json"
        else:
            periods = [spec[k][f] for k in ("period", "comparison") for f in ("from_month", "through_month")]
            path = f"manifests/{spec['kind']}/{'_'.join(periods)}.json"
        try:
            return json.loads(self.container.download_blob(path).readall())
        except ResourceNotFoundError as exc:
            raise InvalidInput("No input manifest found for the requested period or replacement") from exc


class Launcher:
    def __init__(self, jobs, group, job, container):
        self.jobs, self.group, self.job, self.container = jobs, group, job, container

    def __call__(self, run_id):
        template = self.jobs.get(self.group, self.job).template
        matches = [c for c in template.containers if c.name == self.container]
        if len(matches) != 1:
            raise RuntimeError("Supervisor container not found in the ACA job template")
        matches[0].command = ["report-supervisor"]
        matches[0].args = ["resume", run_id]
        body = JobExecutionTemplate(containers=template.containers, init_containers=template.init_containers)
        poller = self.jobs.begin_start(self.group, self.job, template=body)
        poller.result(timeout=90)
        if not poller.done():
            raise TimeoutError("Job launch acknowledgment timed out")


def dispatch_loop(commands, stop):
    while not stop.is_set():
        try:
            if commands.dispatch_one():
                continue
        except Exception as exc:
            LOG.warning("Cannot claim reporting work: %s", type(exc).__name__)
        stop.wait(2)


@contextmanager
def production():
    with ExitStack() as stack:
        mongo = stack.enter_context(MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=8000))
        db = mongo[os.environ["MONGODB_DATABASE"]]
        identity = stack.enter_context(ManagedIdentityCredential(client_id=os.environ.get("AZURE_CLIENT_ID")))

        def container(key):
            return stack.enter_context(ContainerClient.from_container_url(os.environ[key], credential=identity))

        inputs, outputs = container("INPUT_CONTAINER_URL"), container("OUTPUT_CONTAINER_URL")
        arm = stack.enter_context(ContainerAppsAPIClient(identity, os.environ["AZURE_SUBSCRIPTION_ID"]))
        launch = Launcher(
            arm.jobs, os.environ["JOB_RESOURCE_GROUP"], os.environ["JOB_NAME"], os.environ["JOB_CONTAINER"]
        )
        commands = Commands(db, Manifests(inputs), launch)
        auth = Access(
            os.environ["ENTRA_TENANT_ID"], os.environ["ENTRA_AUDIENCE"], os.getenv("ENTRA_SCOPE", "access_as_user")
        )
        catalog = Catalog(db.report_runs, outputs)
        stop = Event()
        worker = Thread(target=dispatch_loop, args=(commands, stop), daemon=True)
        worker.start()
        try:
            yield auth, commands, catalog
        finally:
            stop.set()
            worker.join()
