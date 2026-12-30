#Requires -Version 7.0
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('Init', 'Public', 'Sign')]
    [string] $Action,

    [ValidateNotNullOrEmpty()]
    [string] $KeyName = 'ParseCore.Release.v1'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if (-not $IsWindows) {
    throw 'Release signing requires Windows CNG.'
}

$provider = [System.Security.Cryptography.CngProvider]::MicrosoftSoftwareKeyStorageProvider
$algorithm = [System.Security.Cryptography.CngAlgorithm]::ECDsaP256
$usage = [System.Security.Cryptography.CngKeyUsages]::Signing
$exportPolicy = [System.Security.Cryptography.CngExportPolicies]::None
$key = $null
$signer = $null

try {
    if ($Action -eq 'Init') {
        $parameters = [System.Security.Cryptography.CngKeyCreationParameters]::new()
        $parameters.Provider = $provider
        $parameters.KeyUsage = $usage
        $parameters.ExportPolicy = $exportPolicy
        # Leaving both MachineKey and OverwriteExistingKey unset makes creation
        # user-scoped and lets CNG reject a duplicate name atomically.
        $parameters.KeyCreationOptions = [System.Security.Cryptography.CngKeyCreationOptions]::None
        $key = [System.Security.Cryptography.CngKey]::Create($algorithm, $KeyName, $parameters)
    } else {
        $key = [System.Security.Cryptography.CngKey]::Open(
            $KeyName, $provider, [System.Security.Cryptography.CngKeyOpenOptions]::UserKey
        )
    }

    if ($key.IsMachineKey -or $key.IsEphemeral -or $key.KeyName -cne $KeyName -or
        $key.Algorithm -ne $algorithm -or $key.KeyUsage -ne $usage -or
        $key.ExportPolicy -ne $exportPolicy) {
        throw 'The selected CNG key does not meet the release signing policy.'
    }

    $signer = [System.Security.Cryptography.ECDsaCng]::new($key)
    if ($Action -eq 'Sign') {
        $line = [Console]::ReadLine()
        if ($null -eq $line -or
            ([Console]::IsInputRedirected -and $null -ne [Console]::ReadLine())) {
            throw 'Expected one Base64 message line on standard input.'
        }
        try {
            $message = [Convert]::FromBase64String($line)
        } catch [FormatException] {
            throw 'Invalid Base64 message.'
        }
        if ([Convert]::ToBase64String($message) -cne $line) {
            throw 'Expected canonical Base64 message encoding.'
        }
        $result = $signer.SignData(
            $message,
            [System.Security.Cryptography.HashAlgorithmName]::SHA256,
            [System.Security.Cryptography.DSASignatureFormat]::Rfc3279DerSequence
        )
    } else {
        $result = $signer.ExportSubjectPublicKeyInfo()
    }
    [Console]::WriteLine([Convert]::ToBase64String($result))
} finally {
    if ($null -ne $signer) { $signer.Dispose() }
    if ($null -ne $key) { $key.Dispose() }
}
