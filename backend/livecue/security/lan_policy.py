"""Read-only Windows network inventory and explicit single-interface LAN policy."""
from dataclasses import dataclass
import ipaddress,json,math,os,subprocess

PRIVATE=tuple(ipaddress.IPv4Network(n) for n in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16'))

def private_ipv4(value):
    if type(value) is not str:raise ValueError('private_ipv4_required')
    try:address=ipaddress.IPv4Address(value)
    except ValueError:raise ValueError('private_ipv4_required') from None
    if str(address)!=value or not any(address in subnet for subnet in PRIVATE):raise ValueError('private_ipv4_required')
    return value

@dataclass(frozen=True)
class LANInterface:
    index:int
    address:str
    alias:str
    profile:str

@dataclass(frozen=True)
class LANConfig:
    address:str
    interface_index:int
    port:int=48765
    lifetime:float=1800
    enabled:bool=False
    user_confirmed:bool=False
    def __post_init__(self):
        private_ipv4(self.address)
        if (self.enabled is not True or self.user_confirmed is not True
                or type(self.interface_index) is not int or self.interface_index<=0
                or type(self.port) is not int or not 1<=self.port<=65535
                or type(self.lifetime) not in (int,float) or not math.isfinite(self.lifetime) or not 0<self.lifetime<=1800):
            raise ValueError('explicit_lan_configuration_required')

def require_private(config,interfaces):
    if type(config) is not LANConfig:raise ValueError('explicit_lan_configuration_required')
    config.__post_init__()
    if type(interfaces) not in (tuple,list) or len(interfaces)>128:raise ValueError('private_network_profile_required')
    matches=[i for i in interfaces if type(i) is LANInterface and i.index==config.interface_index and i.address==config.address]
    if len(matches)!=1 or matches[0].profile!='Private':raise ValueError('private_network_profile_required')
    return matches[0]

def _query(script):
    binary=os.path.join(os.environ.get('SystemRoot','C:\\Windows'),'System32/WindowsPowerShell/v1.0/powershell.exe')
    result=subprocess.run([binary,'-NoProfile','-NonInteractive','-Command',script],stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=10,creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode or len(result.stdout)>65536:raise ValueError('network_query_failed')
    return json.loads(result.stdout.decode('utf-8-sig'))

def network_interfaces():
    """No mutation, DNS resolution, SSID, or command-line data is collected."""
    script="""$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.Encoding]::UTF8;
    $rows=@(Get-NetIPAddress -AddressFamily IPv4 | ForEach-Object {
      $ip=$_;$a=@(Get-NetAdapter -InterfaceIndex $ip.InterfaceIndex -Physical -ErrorAction SilentlyContinue);if($a.Count -ne 1 -or -not $a[0].HardwareInterface){return};$p=@(Get-NetConnectionProfile -InterfaceIndex $ip.InterfaceIndex -ErrorAction SilentlyContinue);
      [pscustomobject]@{index=$ip.InterfaceIndex;address=$ip.IPAddress;alias=$ip.InterfaceAlias;
        profile=$(if($p.Count -eq 1){[string]$p[0].NetworkCategory}else{'Unknown'})}
    });ConvertTo-Json -InputObject $rows -Compress"""
    try:
        rows=_query(script)
        if type(rows) is not list or len(rows)>128:raise ValueError()
        interfaces=[]
        for row in rows:
            if type(row) is not dict or type(row.get('index')) is not int or type(row.get('profile')) is not str:raise ValueError()
            try:private_ipv4(row.get('address'))
            except ValueError:continue
            interfaces.append(LANInterface(row['index'],row['address'],str(row.get('alias',''))[:80],row['profile']))
        return tuple(interfaces)
    except Exception:raise ValueError('network_query_failed') from None

def firewall_notice(port):
    if type(port) is not int or not 1<=port<=65535:raise ValueError('invalid_port')
    # Advisory only; failure is never permission to change system policy.
    script="""$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.Encoding]::UTF8;
    $rules=@(Get-NetFirewallRule -Direction Inbound -Enabled True -Action Allow | Where-Object {
      [string]$_.Profile -eq 'Private' -and
      @($_ | Get-NetFirewallPortFilter | Where-Object {([string]$_.Protocol -in @('TCP','6')) -and [string]$_.LocalPort -eq '%d'}).Count -gt 0 -and
      @($_ | Get-NetFirewallAddressFilter | Where-Object {'LocalSubnet' -in $_.RemoteAddress}).Count -gt 0
    });ConvertTo-Json -InputObject ([bool]($rules.Count -gt 0)) -Compress""" % port
    try:return '방화벽 Private·LocalSubnet 규칙 확인' if _query(script) is True else '방화벽 규칙을 확인해 주세요 · Private·LocalSubnet·TCP '+str(port)
    except Exception:return '방화벽 규칙을 조회하지 못했어요 · 직접 확인해 주세요'
