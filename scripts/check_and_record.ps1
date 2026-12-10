# 예약녹화 외부 체크 스크립트 (Windows 작업 스케줄러용)
# 예: 10분 주기 등록 후 스트리머가 라이브면 녹화를 시작하고, 녹화 중이면 조용히 스킵한다.
param(
    [Parameter(Mandatory = $true)][string]$Platform,
    [Parameter(Mandatory = $true)][string]$User,
    [int]$Duration = 0,
    [string]$ApiUrl = "http://localhost:8000",
    [string]$ApiKey = ""
)

$payload = @{ platform = $Platform; id = $User; name = $User }
if ($Duration -gt 0) { $payload.duration_seconds = $Duration }

$headers = @{ "Content-Type" = "application/json" }
if ($ApiKey) { $headers["X-API-Key"] = $ApiKey }

$stamp = Get-Date -Format "HH:mm:ss"
try {
    $resp = Invoke-RestMethod -Uri "$ApiUrl/api/records/manual/start" `
        -Method Post -Body ($payload | ConvertTo-Json) -Headers $headers -ErrorAction Stop
    switch ($resp.code) {
        "started"           { Write-Output "[$stamp] 녹화 시작: $User"; exit 0 }
        "already_recording" { Write-Output "[$stamp] 녹화 중(스킵): $User"; exit 0 }
        default             { Write-Output "[$stamp] 응답: $($resp | ConvertTo-Json -Compress)"; exit 0 }
    }
}
catch {
    $status = $_.Exception.Response.StatusCode.value__
    if ($status -eq 400) { Write-Output "[$stamp] 오프라인(스킵): $User"; exit 0 }
    if ($status -eq 401) { Write-Error "API 키 불일치(401). -ApiKey 값을 확인하세요."; exit 1 }
    Write-Error "API 오류($status): $($_.Exception.Message)"; exit 1
}
