#!/bin/sh
rm dist/*
python -m build
python -m twine upload dist/* --verbose
pip install python-selve --upgrade