"""Local Docker backend for in-place Python execution."""
import asyncio
import os
import subprocess


class DockerPythonBackend:
    def __init__(self, *, location='device'):
        if location not in ('device', 'cloud'):
            raise ValueError('Python 执行位置必须是 device 或 cloud')
        self.location=location

    def profile(self):
        image=os.getenv('ARTORIAS_IMAGE','python:3.12-slim')
        try:
            proc=subprocess.run(['docker','image','inspect',image,'--format','{{.Id}}'],capture_output=True,text=True,timeout=10,check=True)
        except (OSError,subprocess.SubprocessError) as exc:
            raise ValueError('Docker 或预装 Python 镜像不可用；请启动 Docker 并预先拉取镜像') from exc
        digest=proc.stdout.strip()
        if not digest.startswith('sha256:') or len(digest)!=71:raise ValueError('无法确定镜像内容 ID')
        return {'id':'python-default','image':digest,'location':self.location,'memory_mb':256,'cpus':1,'pids':64,'output_bytes':64_000_000,'work_bytes':128_000_000}

    async def command(self,args,limit=128_000,timeout=15):
        proc=await asyncio.create_subprocess_exec('docker',*args,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        async def read(stream,cap):
            data=bytearray()
            while chunk:=await stream.read(65536):
                data.extend(chunk)
                if len(data)>cap:raise ValueError('Docker 输出超出配额')
            return bytes(data)
        try:
            async def complete():
                stdout,stderr=await asyncio.gather(read(proc.stdout,limit),read(proc.stderr,65536))
                await proc.wait()
                return stdout,stderr
            stdout,stderr=await asyncio.wait_for(complete(),timeout)
            if proc.returncode:raise ValueError('Docker 操作失败：'+stderr.decode(errors='replace')[-2000:])
            return stdout
        finally:
            if proc.returncode is None:proc.kill();await proc.wait()

    async def stop(self, execution_id):
        await self.command(['rm','-f','artorias-'+execution_id],timeout=15)
