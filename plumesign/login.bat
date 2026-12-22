@echo off
title Apple ID sign-in
cd /d "%~dp0"
set RUST_LOG=info
echo ============================================================
echo   Sign in with your Apple ID
echo   Type your email, press Enter, then your password, Enter.
echo   Then type the 6-digit code Apple sends to your devices.
echo   Your password goes straight to Apple, not to Sign Kit.
echo   (The password is shown as you type it - nobody else sees it.)
echo ============================================================
echo.
set "EMAIL="
set /p "EMAIL=Apple ID email: "
if "%EMAIL%"=="" (
  echo No email typed.
  goto end
)
"%~dp0plumesign.exe" account login -u "%EMAIL%"
:end
echo.
echo Done. You can close this window and go back to Sign Kit.
pause
