"""
setup.py — TADM installation

In Termux, install with:
  pip install -e . --break-system-packages

This registers the `tadm` command in $PREFIX/bin/ so it's available
from any Termux session without `python -m tadm`.
"""

from setuptools import setup, find_packages

setup(
    name="tadm",
    version="0.1.0",
    description="Termux Advanced Download Manager — aria2c + yt-dlp with Android lifecycle awareness",
    packages=find_packages(),
    python_requires=">=3.8",
    # Zero runtime dependencies beyond stdlib.
    # aria2c, yt-dlp, and Termux:API are system-level tools installed via:
    #   pkg install aria2 yt-dlp termux-api
    install_requires=[],
    entry_points={
        "console_scripts": [
            "tadm=tadm.__main__:main",
        ],
    },
    classifiers=[
        "Environment :: Console",
        "Operating System :: Android",
        "Topic :: Internet :: File Transfer Protocol (FTP)",
    ],
)
