#Requires -RunAsAdministrator
# Explicit inbound exceptions for one mirrored WSL LAN. No global policy changes.
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][ipaddress] $Address,
    [ValidateRange(1,65535)][int] $Port = 8787,
    [ValidateRange(0,30)][int] $ClientPrefixLength = 0,
    [ipaddress] $GrePeer,
    [switch] $Remove
)
$ErrorActionPreference = 'Stop'
$WSL = '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}'
$ip = $Address.IPAddressToString
if ($Address.AddressFamily -ne 'InterNetwork') { throw 'An IPv4 LAN address is required' }
$prefix = "ULTEPlus-$ip-$Port"
$names = @('Web', 'Discovery', 'GRE')
if ($Remove) {
    foreach ($label in $names) {
        if ($PSCmdlet.ShouldProcess("$prefix-$label", 'Remove ULTEPlus firewall rules')) {
            Get-NetFirewallRule -Name "$prefix-$label" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
            Get-NetFirewallHyperVRule -Name "$prefix-WSL-$label" -ErrorAction SilentlyContinue | Remove-NetFirewallHyperVRule
        }
    }
    return
}
$nic = Get-NetIPAddress -AddressFamily IPv4 -IPAddress $ip -AddressState Preferred
if (@($nic).Count -ne 1 -or $nic.PrefixLength -lt 8 -or $nic.PrefixLength -gt 30) {
    throw 'Select one active LAN address with a valid IPv4 subnet'
}
$bytes = $Address.GetAddressBytes()
if (-not ($bytes[0] -eq 10 -or ($bytes[0] -eq 172 -and $bytes[1] -ge 16 -and $bytes[1] -le 31) -or
          ($bytes[0] -eq 192 -and $bytes[1] -eq 168))) { throw 'Use a private LAN' }
$min = if ($bytes[0] -eq 10) { 8 } elseif ($bytes[0] -eq 172) { 12 } else { 16 }
if (-not $ClientPrefixLength) { $ClientPrefixLength = $nic.PrefixLength }
if ($ClientPrefixLength -lt $min -or $ClientPrefixLength -gt $nic.PrefixLength) {
    throw 'Client subnet must include this LAN and stay in private address space'
}
$network = $Address.GetAddressBytes()
$broadcast = $Address.GetAddressBytes()
for ($i = 0; $i -lt 4; $i++) {
    $bits = [Math]::Max(0, [Math]::Min(8, [int]$nic.PrefixLength - $i*8))
    $mask = (255 -shl (8 - $bits)) -band 255
    $clientBits = [Math]::Max(0, [Math]::Min(8, $ClientPrefixLength - $i*8))
    $network[$i] = $bytes[$i] -band ((255 -shl (8 - $clientBits)) -band 255)
    $broadcast[$i] = ($bytes[$i] -band $mask) -bor (255 -bxor $mask)
}
$subnet = ($network -join '.') + '/' + $ClientPrefixLength
if ($GrePeer) {
    if ($GrePeer.AddressFamily -ne 'InterNetwork' -or $GrePeer.Equals($Address)) {
        throw 'Specify the other GRE endpoint using its IPv4 address'
    }
    $peerBytes = $GrePeer.GetAddressBytes()
    for ($i = 0; $i -lt 4; $i++) {
        $bits = [Math]::Max(0, [Math]::Min(8, $ClientPrefixLength - $i*8))
        $mask = (255 -shl (8 - $bits)) -band 255
        if (($peerBytes[$i] -band $mask) -ne $network[$i]) {
            throw 'GRE endpoint must be within the authorized client subnet'
        }
    }
    $gateway = $GrePeer.IPAddressToString
} else {
    $gateway = Get-NetRoute -InterfaceIndex $nic.InterfaceIndex -DestinationPrefix '0.0.0.0/0' |
        Sort-Object RouteMetric | Select-Object -First 1 -ExpandProperty NextHop
}
$null = Get-NetFirewallHyperVVMSetting -PolicyStore ActiveStore -Name $WSL
$rules = @(
    @{Label='Web'; Protocol='TCP'; Port=$Port; Local=@($ip); Remote=$subnet}
    @{Label='Discovery'; Protocol='UDP'; Port=10001; Local=@($ip,($broadcast -join '.'),'255.255.255.255','233.89.188.1'); Remote=$subnet}
)
if ($gateway -and $gateway -ne '0.0.0.0') {
    $rules += @{Label='GRE'; Protocol='47'; Local=@($ip); Remote=$gateway}
}
foreach ($rule in $rules) {
    $label = $rule.Label
    $hostName = "$prefix-$label"
    $vmName = "$prefix-WSL-$label"
    $options = @{Direction='Inbound'; Action='Allow'; Enabled='True'; Protocol=$rule.Protocol}
    if ($PSCmdlet.ShouldProcess("$ip on $subnet", "Allow ULTEPlus $label for Windows and WSL")) {
        $win = @{Name=$hostName; DisplayName=$hostName; InterfaceAlias=$nic.InterfaceAlias
                 LocalAddress=$rule.Local; RemoteAddress=$rule.Remote}
        $vm = @{Name=$vmName; DisplayName=$vmName; VMCreatorId=$WSL
                LocalAddresses=$rule.Local; RemoteAddresses=$rule.Remote}
        if ($rule.Port) { $win.LocalPort = $rule.Port; $vm.LocalPorts = $rule.Port }
        if (-not (Get-NetFirewallRule -Name $hostName -ErrorAction SilentlyContinue)) {
            New-NetFirewallRule @win @options | Out-Null
        } else {
            Set-NetFirewallRule -Name $hostName -RemoteAddress $rule.Remote -LocalAddress $rule.Local -InterfaceAlias $nic.InterfaceAlias -Enabled True
        }
        if (-not (Get-NetFirewallHyperVRule -Name $vmName -ErrorAction SilentlyContinue)) {
            New-NetFirewallHyperVRule @vm @options | Out-Null
        } else {
            Set-NetFirewallHyperVRule -Name $vmName -RemoteAddresses $rule.Remote -LocalAddresses $rule.Local -Enabled True
        }
        Write-Output "Configured $label from $($rule.Remote)"
    }
}
