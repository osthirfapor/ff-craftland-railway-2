@echo off
setlocal
cd /d "%~dp0"

git rev-parse --is-inside-work-tree >nul 2>&1
if errorlevel 1 (
  echo This folder is not a Git repository yet.
  echo First create a GitHub repository, then run:
  echo   git init
  echo   git add .
  echo   git commit -m "Initial project upload"
  echo   git branch -M main
  echo   git remote add origin YOUR_GITHUB_REPOSITORY_URL
  echo   git push -u origin main
  echo Then run this file for future updates.
  pause
  exit /b 1
)

git remote get-url origin >nul 2>&1
if errorlevel 1 (
  echo No GitHub remote named origin is configured.
  echo Configure it with: git remote add origin YOUR_GITHUB_REPOSITORY_URL
  pause
  exit /b 1
)

git add -A
git diff --cached --quiet
if not errorlevel 1 (
  echo No changes to upload.
  exit /b 0
)

set "MESSAGE=%*"
if "%MESSAGE%"=="" set "MESSAGE=Update project"
git commit -m "%MESSAGE%"
if errorlevel 1 exit /b 1
git push -u origin HEAD
if errorlevel 1 (
  echo Push failed. Check GitHub authentication and branch permissions.
  pause
  exit /b 1
)
echo GitHub updated. Railway will deploy automatically if its GitHub service is connected.
pause
