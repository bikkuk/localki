const { app, BrowserWindow, ipcMain, dialog, shell } = require('electron')
const path = require('path')
const { spawn, execFileSync } = require('child_process')
const http = require('http')
const fs = require('fs')

function resolveExistingPath(...candidates) {
  for (const candidate of candidates) {
    if (candidate && fs.existsSync(candidate)) return candidate
  }
  return candidates[0]
}

function projectPath(...segments) {
  const appPath = app.getAppPath()
  return resolveExistingPath(
    path.join(appPath, ...segments),
    path.join(appPath, '..', ...segments),
    path.join(__dirname, '..', '..', '..', ...segments),
    path.join(__dirname, '..', '..', ...segments)
  )
}

let mainWindow = null
let backendProcess = null
const BACKEND_PORT = 8000
const BACKEND_URL = `http://127.0.0.1:${BACKEND_PORT}`

function getBundledPython() {
  if (process.env.RAG_BACKEND_PYTHON && fs.existsSync(process.env.RAG_BACKEND_PYTHON)) {
    return process.env.RAG_BACKEND_PYTHON
  }

  const backendDir = projectPath('backend')
  const venvCandidates = process.platform === 'win32'
    ? [
        path.join(backendDir, '.venv', 'Scripts', 'python.exe'),
        path.join(backendDir, 'venv', 'Scripts', 'python.exe')
      ]
    : [
        path.join(backendDir, '.venv', 'bin', 'python'),
        path.join(backendDir, 'venv', 'bin', 'python')
      ]

  return venvCandidates.find(candidate => fs.existsSync(candidate)) || null
}

function findPython() {
  const bundled = getBundledPython()
  if (bundled) return bundled

  const candidates = process.platform === 'win32'
    ? [
        { cmd: 'py', args: ['-3', '--version'] },
        { cmd: 'python', args: ['--version'] }
      ]
    : [
        { cmd: 'python3', args: ['--version'] },
        { cmd: 'python', args: ['--version'] }
      ]

  for (const candidate of candidates) {
    try {
      const out = execFileSync(candidate.cmd, candidate.args, { timeout: 3000 })
      const text = String(out || '')
      if (text.includes('Python 3')) return candidate.cmd
    } catch (error) {
      const stderr = error && error.stderr ? String(error.stderr) : ''
      if (stderr.includes('Python 3')) return candidate.cmd
    }
  }

  return process.platform === 'win32' ? 'python' : 'python3'
}

function buildPythonArgs() {
  const pythonExe = findPython()
  const baseArgs = [
    '-m', 'uvicorn', 'main:app',
    '--host', '127.0.0.1',
    '--port', String(BACKEND_PORT),
    '--log-level', 'warning'
  ]

  if (path.basename(pythonExe).toLowerCase() === 'py') {
    return { pythonExe, args: ['-3', ...baseArgs] }
  }
  return { pythonExe, args: baseArgs }
}

function isBackendRunning() {
  return new Promise(resolve => {
    http.get(`${BACKEND_URL}/api/knowledge/health`, res => {
      resolve(res.statusCode === 200)
    }).on('error', () => resolve(false))
  })
}

async function startBackend() {
  const alreadyUp = await isBackendRunning()
  if (alreadyUp) {
    console.log('Backend already running — skipping spawn')
    return
  }

  const backendDir = projectPath('backend')
  const mainPy = path.join(backendDir, 'main.py')
  if (!fs.existsSync(mainPy)) {
    console.error('Backend main.py not found at', mainPy)
    return
  }

  const { pythonExe, args } = buildPythonArgs()
  console.log('Starting backend with Python:', pythonExe)
  backendProcess = spawn(pythonExe, args, {
    cwd: backendDir,
    env: { ...process.env, PYTHONPATH: backendDir },
    stdio: ['ignore', 'pipe', 'pipe']
  })

  backendProcess.stdout.on('data', d => process.stdout.write(`[backend] ${d}`))
  backendProcess.stderr.on('data', d => process.stderr.write(`[backend] ${d}`))
  backendProcess.on('exit', code => console.log(`Backend exited with code ${code}`))
}

function waitForBackend(retries = 20, interval = 500) {
  return new Promise((resolve, reject) => {
    let attempts = 0
    const check = () => {
      http.get(`${BACKEND_URL}/api/knowledge/health`, res => {
        if (res.statusCode === 200) resolve(true)
        else retry()
      }).on('error', () => retry())
    }
    const retry = () => {
      attempts++
      if (attempts >= retries) reject(new Error('Backend did not start in time'))
      else setTimeout(check, interval)
    }
    check()
  })
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1280,
    height: 900,
    minWidth: 900,
    minHeight: 600,
    title: 'LocalKI Workstation',
    backgroundColor: '#0f1117',
    webPreferences: {
      preload: resolveExistingPath(
        path.join(app.getAppPath(), 'src', 'preload', 'preload.js'),
        path.join(__dirname, '..', 'preload', 'preload.js'),
        path.join(app.getAppPath(), 'electron', 'src', 'preload', 'preload.js')
      ),
      contextIsolation: true,
      nodeIntegration: false,
    },
  })

  const isDev = process.env.NODE_ENV === 'development' || process.argv.includes('--dev')
  if (isDev) {
    mainWindow.loadURL('http://localhost:5173')
    mainWindow.webContents.openDevTools()
  } else {
    mainWindow.loadFile(projectPath('frontend', 'dist', 'index.html'))
  }

  mainWindow.on('closed', () => { mainWindow = null })
}

ipcMain.handle('select-folder', async () => {
  const result = await dialog.showOpenDialog(mainWindow, {
    properties: ['openDirectory'],
    title: 'Select document folder to ingest',
  })
  return result.canceled ? null : result.filePaths[0]
})

ipcMain.handle('select-file', async () => {
  const result = await dialog.showOpenDialog(mainWindow, {
    properties: ['openFile'],
    filters: [
      { name: 'Documents', extensions: ['pdf', 'txt', 'md', 'docx', 'png', 'jpg', 'jpeg', 'tiff', 'bmp', 'webp'] },
    ],
    title: 'Select file to ingest',
  })
  return result.canceled ? null : result.filePaths[0]
})

ipcMain.handle('open-path', async (_, filePath) => {
  await shell.openPath(filePath)
})

ipcMain.handle('get-backend-url', () => BACKEND_URL)

ipcMain.handle('open-source-file', async (_, filePath, pageNumber) => {
  if (!fs.existsSync(filePath)) {
    return { success: false, error: 'Datei nicht gefunden: ' + filePath }
  }
  const ext = path.extname(filePath).toLowerCase()
  if (ext === '.pdf' && pageNumber >= 0) {
    const { exec } = require('child_process')
    const acrobat = 'C:\\Program Files\\Adobe\\Acrobat DC\\Acrobat\\Acrobat.exe'
    const reader = 'C:\\Program Files (x86)\\Adobe\\Acrobat Reader DC\\Reader\\AcroRd32.exe'
    if (fs.existsSync(acrobat)) {
      exec(`"${acrobat}" /A "page=${pageNumber}" "${filePath}"`)
      return { success: true }
    } else if (fs.existsSync(reader)) {
      exec(`"${reader}" /A "page=${pageNumber}" "${filePath}"`)
      return { success: true }
    }
  }
  const result = await shell.openPath(filePath)
  if (result) return { success: false, error: result }
  return { success: true }
})

ipcMain.handle('start-watcher', async () => {
  const venvPython = path.join(__dirname, '..', '..', '..', 'backend', '.venv', 'Scripts', 'python.exe')
  const script = path.join(__dirname, '..', '..', '..', 'backend', 'core', 'ai_core', 'automation', 'watcher_service.py')
  const proc = require('child_process').spawn(venvPython, [script], {
    detached: true,
    stdio: 'ignore',
    cwd: path.join(__dirname, '..', '..', '..', 'backend'),
  })
  proc.unref()
  return { status: 'started', pid: proc.pid }
})

ipcMain.handle('stop-watcher', async (_, pid) => {
  try {
    process.kill(pid)
    return { status: 'stopped' }
  } catch {
    return { status: 'not_running' }
  }
})

ipcMain.handle('save-file', async (_, buffer, defaultName) => {
  const result = await dialog.showSaveDialog({
    defaultPath: defaultName,
    filters: [
      { name: 'PDF', extensions: ['pdf'] },
      { name: 'Word Document', extensions: ['docx'] },
    ],
  })
  if (!result.canceled && result.filePath) {
    fs.writeFileSync(result.filePath, Buffer.from(buffer))
    return { saved: true, path: result.filePath }
  }
  return { saved: false }
})

app.whenReady().then(async () => {
  await startBackend()
  try {
    await waitForBackend()
    console.log('Backend ready')
  } catch (e) {
    dialog.showErrorBox(
      'Startup Failed',
      'Backend did not start in time. Check Python installation.'
    )
    app.quit()
    return
  }
  createWindow()
})

app.on('window-all-closed', () => {
  if (backendProcess) {
    backendProcess.kill()
    backendProcess = null
  }
  if (process.platform !== 'darwin') app.quit()
})

app.on('activate', () => {
  if (!mainWindow) createWindow()
})

process.on('exit', () => {
  if (backendProcess) backendProcess.kill()
})
