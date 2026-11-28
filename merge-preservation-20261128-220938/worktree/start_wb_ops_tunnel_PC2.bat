@echo off
setlocal
chcp 65001 >nul

set "KEY=%USERPROFILE%\.ssh\id_ed25519"
if not exist "%KEY%" (
  echo Не найден SSH-ключ: %KEY%
  pause
  exit /b 1
)

rem A 502 response means the tunnel reaches nginx but the application needs repair.
for /f %%H in ('curl.exe --noproxy "*" -s -o NUL -w "%%{http_code}" --max-time 3 http://127.0.0.1:8080/health 2^>NUL') do set "HEALTH=%%H"
if "%HEALTH%"=="200" (
  echo Туннель ПК2 уже работает: http://127.0.0.1:8080/
  pause
  exit /b 0
)
if "%HEALTH%"=="502" (
  echo Туннель ПК2 подключен, но сервер WB OPS возвращает 502 Bad Gateway.
  echo Нужна проверка службы wb-ops на сервере.
  pause
  exit /b 1
)

rem PC2 uses Ethernet. Bind SSH to its IPv4 address to bypass happ-xray.
for /f "delims=" %%I in ('powershell.exe -NoProfile -Command "$n=[Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces(); foreach($i in $n){if($i.Name -eq 'Ethernet' -and $i.OperationalStatus -eq 'Up'){foreach($a in $i.GetIPProperties().UnicastAddresses){if($a.Address.AddressFamily -eq 'InterNetwork'){Write-Output $a.Address.IPAddressToString; exit}}}}"') do set "SOURCE_IP=%%I"
if not defined SOURCE_IP (
  echo Не найден IPv4 активного подключения Ethernet на ПК2.
  pause
  exit /b 1
)

echo Подключаю ПК2 через Ethernet %SOURCE_IP%...
echo Откройте http://127.0.0.1:8080/ и не закрывайте это окно.
echo.
ssh -b %SOURCE_IP% -p 443 -i "%KEY%" -N ^
  -o ConnectTimeout=10 ^
  -o ExitOnForwardFailure=yes ^
  -o ServerAliveInterval=30 ^
  -o ServerAliveCountMax=3 ^
  -L 8080:127.0.0.1:80 ^
  ubuntu@185.149.145.12

echo.
echo Туннель ПК2 остановлен. Проверьте сеть и сервер WB OPS.
pause
exit /b 1
