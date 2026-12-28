param(
  [Parameter(Mandatory = $true)][string]$PackageRoot
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path -LiteralPath $PackageRoot).Path.TrimEnd("\", "/")
$prefix = $root + [System.IO.Path]::DirectorySeparatorChar
$manifestPath = Join-Path $root "ASSET-RIGHTS.json"
if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
  throw "Public asset rights manifest is missing."
}
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
if ($manifest.schema_version -ne 1) {
  throw "Unsupported public asset rights manifest schema."
}
$entries = @{}
foreach ($entry in @($manifest.assets)) {
  $path = [string]$entry.path
  if (-not $path -or $path -match '(^/|\\|(^|/)\.\.(/|$)|:)' -or $entries.ContainsKey($path)) {
    throw "Invalid or duplicate asset rights path: $path"
  }
  $entries[$path] = $entry
}

# Inspect without following junctions/symlinks. The release stage must be a
# closed tree; a link must never turn the evidence gate into an outside scan.
$files = @()
$pending = [System.Collections.Generic.Queue[string]]::new()
$pending.Enqueue($root)
while ($pending.Count) {
  $directory = $pending.Dequeue()
  if ((Get-Item -LiteralPath $directory -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw "Linked directory is forbidden in a release stage."
  }
  foreach ($item in Get-ChildItem -LiteralPath $directory -Force) {
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
      throw "Linked file or directory is forbidden in a release stage."
    }
    if ($item.PSIsContainer) { $pending.Enqueue($item.FullName) }
    else { $files += $item }
  }
}
$images = @($files | Where-Object {
  $_.Extension.ToLowerInvariant() -in @(".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".ico", ".avif", ".bmp", ".tif", ".tiff")
})
$issues = [System.Collections.Generic.List[string]]::new()
foreach ($image in $images) {
  $relative = $image.FullName.Substring($root.Length + 1).Replace("\", "/")
  if (-not $entries.ContainsKey($relative)) {
    $issues.Add("Unregistered image: $relative")
    continue
  }
  $entry = $entries[$relative]
  $hash = (Get-FileHash -LiteralPath $image.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
  if ($entry.sha256 -notmatch '^[0-9a-f]{64}$' -or $entry.sha256 -cne $hash) {
    $issues.Add("Image differs from reviewed asset: $relative")
  }
  if ($entry.redistribution -ne "documented" -or
      -not $entry.author -or -not $entry.source -or -not $entry.license -or
      -not $entry.reviewed_by -or $entry.reviewed_on -notmatch '^\d{4}-\d{2}-\d{2}$') {
    $issues.Add("Redistribution evidence is incomplete: $relative")
    continue
  }
  $evidence = @($entry.evidence | Where-Object { $_.purpose -eq "redistribution_license" })
  if (-not $evidence.Count) { $issues.Add("Redistribution license evidence is missing: $relative") }
  foreach ($record in $evidence) {
    $evidenceRelative = [string]$record.path
    if ($evidenceRelative -notmatch '^licenses/assets/[^:]+$' -or
        $evidenceRelative -match '(\\|(^|/)\.\.(/|$))') {
      $issues.Add("Invalid license evidence path: $relative")
      continue
    }
    $evidencePath = [IO.Path]::GetFullPath((Join-Path $root $evidenceRelative))
    if (-not $evidencePath.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) -or
        -not (Test-Path -LiteralPath $evidencePath -PathType Leaf)) {
      $issues.Add("License evidence is absent from package: $relative")
      continue
    }
    $evidenceHash = (Get-FileHash -LiteralPath $evidencePath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($record.sha256 -notmatch '^[0-9a-f]{64}$' -or $record.sha256 -cne $evidenceHash) {
      $issues.Add("License evidence hash does not match: $relative")
    }
  }
}
if ($issues.Count) {
  throw ("Public package blocked by asset rights evidence gate:`n" + ($issues -join "`n"))
}
Write-Host "Public asset evidence gate passed for $($images.Count) image(s)."
