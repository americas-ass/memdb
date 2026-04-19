from setuptools import setup

setup(
    name="memdb",
    version="1.0.0",
    description="In-Memory Database with SQL",
    py_modules=["memdb"],
    python_requires=">=3.10",
    entry_points={
        "console_scripts": [
            "memdb=memdb:main",
        ],
    },
    classifiers=[
        "Programming Language :: Python :: 3",
        "License :: Other/Proprietary License",
        "Operating System :: OS Independent",
    ],
)
