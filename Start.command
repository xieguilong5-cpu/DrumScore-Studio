#!/bin/zsh
set -euo pipefail
umask 077
cd "${0:A:h}"
export PATH="/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$HOME/.deno/bin"
dest="$HOME/Library/Application Support/DrumScore Studio NC"
app="$dest/app"
mkdir -p "$app/static" "$dest/tools"
for f in *.py *.js static/*.js static/index.html static/style.css requirements.lock; do
  /usr/bin/cmp -s "$f" "$app/$f" || /bin/cp "$f" "$app/$f"
done
cd "$dest"
export UV_PYTHON_INSTALL_DIR="$dest/python" UV_CACHE_DIR="$dest/cache" UV_NO_CONFIG=1
if [[ ! -x tools/uv ]]; then
  echo "首次运行，正在下载和校验 uv …"
  case "$(/usr/bin/uname -m)" in
    arm64) wheel=e4/66/ba257c91d69921d773f523c9e4c3ffb04e233694c415517f5ef797403a4f/uv-0.12.3-py3-none-macosx_11_0_arm64.whl
    hash=7c99f2524fe4b11d74dec85cef9b4d8b725d142dec04cd237f1c06fbdae1ee54 ;;
    x86_64) wheel=ed/52/7d23602e140bdd5bb25ffa8bf3943a86688e8cd558a9894dfbb83728e943/uv-0.12.3-py3-none-macosx_10_12_x86_64.whl
    hash=0550669163cc67d5a7dc8e1702bc011e4a075a4ae52ad50891be654fc6635e0d ;;
    *) echo "暂不支持此机型"; exit 1;;
  esac
  curl --proto '=https' -fsSL --retry 3 --connect-timeout 20 "https://files.pythonhosted.org/packages/$wheel" -o tools/uv.whl
  echo "$hash  tools/uv.whl" | shasum -a 256 -c -
  unzip -p tools/uv.whl '*/scripts/uv' > tools/uv.new
  chmod 700 tools/uv.new
  mv tools/uv.new tools/uv
fi
if [[ ! -x env/bin/python ]] || ! cmp -s app/requirements.lock installed.lock; then
  echo "正在准备独立 Python 环境和视频处理工具，请保持联网。"
  export UV_PYTHON_NO_BIN=1
  if [[ ! -x env/bin/python ]]; then
    tools/uv venv --managed-python --python 3.12.13 env
  fi
  tools/uv pip install --python env/bin/python --only-binary :all: --require-hashes -r app/requirements.lock --index-url https://pypi.org/simple
  cp app/requirements.lock installed.lock
fi
ln -sf "$(env/bin/python -c 'import imageio_ffmpeg as f; print(f.get_ffmpeg_exe())')" tools/ffmpeg
export PATH="$dest/tools:$PATH"
exec env/bin/python app/launch.py "$@"
