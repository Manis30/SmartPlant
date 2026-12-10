param(
    [string]$BackupDirectory = ".\backups",
    [ValidateRange(1, 3650)]
    [int]$RetentionDays = 30
)

$ErrorActionPreference = "Stop"

if (-not $env:DATABASE_URL) {
    throw "Set DATABASE_URL to a PostgreSQL connection URL before running this backup."
}

$pgDumpCommand = Get-Command pg_dump -ErrorAction SilentlyContinue
$pgRestoreCommand = Get-Command pg_restore -ErrorAction SilentlyContinue
if (-not $pgDumpCommand -or -not $pgRestoreCommand) {
    throw "PostgreSQL client tools pg_dump and pg_restore must be installed and available on PATH."
}

$normalizedUrl = $env:DATABASE_URL -replace '^postgresql\+[^:]+://', 'postgresql://'
try {
    $databaseUri = [Uri]$normalizedUrl
} catch {
    throw "DATABASE_URL is not a valid PostgreSQL URL."
}
if ($databaseUri.Scheme -notin @("postgresql", "postgres")) {
    throw "DATABASE_URL must use PostgreSQL."
}

$userInfo = $databaseUri.UserInfo.Split(":", 2)
$oldPgEnvironment = @{}
foreach ($key in @("PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD", "PGSSLMODE")) {
    $oldPgEnvironment[$key] = [Environment]::GetEnvironmentVariable($key, "Process")
}

$query = @{}
foreach ($part in $databaseUri.Query.TrimStart("?").Split("&", [StringSplitOptions]::RemoveEmptyEntries)) {
    $pair = $part.Split("=", 2)
    if ($pair.Length -eq 2) {
        $query[[Uri]::UnescapeDataString($pair[0])] = [Uri]::UnescapeDataString($pair[1])
    }
}

$env:PGHOST = $databaseUri.Host
$env:PGPORT = if ($databaseUri.IsDefaultPort) { "5432" } else { [string]$databaseUri.Port }
$env:PGDATABASE = [Uri]::UnescapeDataString($databaseUri.AbsolutePath.TrimStart("/"))
if ($userInfo.Length -gt 0) { $env:PGUSER = [Uri]::UnescapeDataString($userInfo[0]) }
if ($userInfo.Length -gt 1) { $env:PGPASSWORD = [Uri]::UnescapeDataString($userInfo[1]) }
if ($query.ContainsKey("sslmode")) { $env:PGSSLMODE = $query["sslmode"] }

$resolvedBackupDirectory = [IO.Path]::GetFullPath($BackupDirectory)
New-Item -ItemType Directory -Path $resolvedBackupDirectory -Force | Out-Null
$stamp = [DateTime]::UtcNow.ToString("yyyyMMddTHHmmssZ")
$archivePath = Join-Path $resolvedBackupDirectory "smartplant-$stamp.dump"
$temporaryPath = "$archivePath.partial"

try {
    & $pgDumpCommand.Source --format=custom --no-owner --no-acl --file=$temporaryPath
    if ($LASTEXITCODE -ne 0) {
        throw "pg_dump failed with exit code $LASTEXITCODE."
    }

    & $pgRestoreCommand.Source --list $temporaryPath | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "pg_restore could not read the generated archive (exit code $LASTEXITCODE)."
    }

    Move-Item -LiteralPath $temporaryPath -Destination $archivePath
    $cutoff = [DateTime]::UtcNow.AddDays(-$RetentionDays)
    Get-ChildItem -LiteralPath $resolvedBackupDirectory -Filter "smartplant-*.dump" -File |
        Where-Object { $_.LastWriteTimeUtc -lt $cutoff } |
        ForEach-Object { Remove-Item -LiteralPath $_.FullName -Force }

    Write-Output "Backup created and verified: $archivePath"
} finally {
    if (Test-Path -LiteralPath $temporaryPath) {
        Remove-Item -LiteralPath $temporaryPath -Force
    }
    foreach ($key in $oldPgEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($key, $oldPgEnvironment[$key], "Process")
    }
}
