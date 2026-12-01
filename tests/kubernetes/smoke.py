"""Local disposable-Kind smoke test. Never targets a cloud context."""
import argparse
import base64
import json
from pathlib import Path
import secrets
import subprocess

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--kubeconfig", required=True)
parser.add_argument("phase", choices=["setup", "check"])
args = parser.parse_args()
BASE = ["kubectl", "--kubeconfig", args.kubeconfig, "--context", "kind-eaaf-helm-check"]
NAMESPACE = "eaaf-helm-check"


def kube(*arguments, data=None):
    result = subprocess.run(BASE + ["-n", NAMESPACE] + list(arguments), input=data,
                            capture_output=True, text=True, check=False)
    if result.returncode:
        # Do not echo stdin or command arguments that might contain credentials.
        raise SystemExit("Kubernetes smoke-test command failed: " + result.stderr)
    return result.stdout


context = subprocess.run(BASE + ["config", "current-context"], capture_output=True, text=True, check=True).stdout.strip()
if context != "kind-eaaf-helm-check":
    raise SystemExit("Use only the disposable kind-eaaf-helm-check kubeconfig")

if args.phase == "setup":
    kube("apply", "-f", "-", data=json.dumps({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": NAMESPACE}}))
    password = secrets.token_urlsafe(32)
    values = {"EAAF_" + name + "_API_KEY": secrets.token_urlsafe(32)
              for name in ("GLOBAL", "HR", "IT", "MARKETING")}
    values.update(LITELLM_MASTER_KEY="sk-" + secrets.token_urlsafe(32),
                  EAAF_MOCK_API_KEY="sk-" + secrets.token_urlsafe(32),
                  POSTGRES_PASSWORD=password,
                  EAAF_DATABASE_URL=f"postgresql://eaaf:{password}@postgres:5432/eaaf")
    kube("apply", "-f", "-", data=json.dumps({"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "eaaf-test-credentials"}, "stringData": values}))
    kube("apply", "-f", str(Path(__file__).with_name("postgres.yaml")))
    kube("rollout", "status", "deployment/postgres", "--timeout=180s")
    print("PASS disposable database and fresh test credentials ready; no key values displayed")
else:
    pods = json.loads(kube("get", "pods", "-l", "app.kubernetes.io/instance=core,app.kubernetes.io/component=gateway", "-o", "json"))["items"]
    assert len(pods) == 2
    addresses = [pod["status"]["podIP"] for pod in pods]
    work = json.loads(kube("get", "pods", "-l", "app.kubernetes.io/instance=work,app.kubernetes.io/component=work", "-o", "json"))["items"][0]["metadata"]["name"]
    secret = json.loads(kube("get", "secret", "eaaf-test-credentials", "-o", "json"))
    key = base64.b64decode(secret["data"]["EAAF_HR_API_KEY"]).decode()
    # Pass the key over stdin, never as an argv item or printed log.
    program = """
import json,sys,urllib.request,urllib.error
data=json.load(sys.stdin)
def call(url, expected, knowledge=False, key=True):
    body={'model':'eaaf-mock-hr','messages':[{'role':'user','content':'How do I request leave?'}]}
    if knowledge: body['use_knowledge']=True
    headers={'Content-Type':'application/json'}
    if key: headers['Authorization']='Bearer '+data['key']
    request=urllib.request.Request(url,data=json.dumps(body).encode(),headers=headers)
    try:
        with urllib.request.urlopen(request,timeout=30) as response:
            status=response.status; result=json.load(response)
    except urllib.error.HTTPError as error:
        status=error.code; result=json.load(error)
    assert status==expected, 'Unexpected HTTP status: '+str(status)
    if knowledge and expected==200: assert result['sources'][0]['id']=='hr-leave'
    return result
work='http://127.0.0.1:8001/chat/hr/completions'
call(work,200,knowledge=True)
for ip in data['addresses']: call('http://'+ip+':8000/v1/chat/completions',200)
call(work,200)
call(work,429)
call(work,401,key=False)
print('PASS Work department RAG through Core and LiteLLM mock')
print('PASS both Gateway replicas accept the same application key')
print('PASS shared daily quota stops at four admissions; anonymous request rejected')
"""
    print(kube("exec", "-i", work, "--", "python", "-c", program,
               data=json.dumps({"key": key, "addresses": addresses})).strip())
    report = json.loads(kube("exec", pods[0]["metadata"]["name"], "--", "python", "-m", "eaaf.usage"))
    assert sum(row["requests"] for row in report if row["decision"] == "completed") == 4
    assert sum(row["simulated_cost_cents"] for row in report) == 8
    print("PASS shared audit records four completions and eight simulated cents")
    kube("delete", "pod", pods[0]["metadata"]["name"], "--wait=true")
    kube("rollout", "status", "deployment/core-eaaf-core-gateway", "--timeout=180s")
    replacement = json.loads(kube("get", "pods", "-l", "app.kubernetes.io/instance=core,app.kubernetes.io/component=gateway", "-o", "json"))["items"]
    assert len(replacement) == 2
    assert pods[0]["metadata"]["name"] not in [pod["metadata"]["name"] for pod in replacement]
    old_names = {pod["metadata"]["name"] for pod in pods}
    new_pod = next(pod["metadata"]["name"] for pod in replacement if pod["metadata"]["name"] not in old_names)
    after = json.loads(kube("exec", new_pod, "--", "python", "-m", "eaaf.usage"))
    assert after == report
    key_check = """
import json,os,urllib.request,urllib.error
request=urllib.request.Request('http://127.0.0.1:8000/v1/chat/completions',
    data=json.dumps({'model':'eaaf-mock-hr','messages':[{'role':'user','content':'replacement check'}]}).encode(),
    headers={'Authorization':'Bearer '+os.environ['EAAF_HR_API_KEY'],'Content-Type':'application/json'})
try: urllib.request.urlopen(request,timeout=10)
except urllib.error.HTTPError as error: assert error.code==429
else: raise SystemExit('Shared quota was lost after pod replacement')
"""
    kube("exec", new_pod, "--", "python", "-c", key_check)
    print("PASS Gateway pod replacement preserves keys and shared audit")
