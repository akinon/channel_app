from setuptools import setup, find_packages

with open("README.md") as f:
    long_description = f.read()

setup(
    name="channel_app",
    version="0.0.163",
    packages=find_packages(include=["channel_app", "channel_app.*"]),
    url="https://github.com/akinon/channel_app",
    description="Channel app for Sales Channels",
    long_description=long_description,
    long_description_content_type="text/markdown",
    author="akinonteam",
    python_requires=">=3.10",
    # We should pin the below to work with all the way from py27 to upto py39
    install_requires=[
        "requests",
        "python-dotenv",
        "psycopg2-binary",
        "sqlalchemy",
        "alembic",
        "boto3",
    ],
    extras_require={
        "snapshot": [
            "pyarrow>=17.0.0",
            "duckdb>=1.1.3",
        ],
    },
    include_package_data=True,
    package_data={
        "channel_app": ["alembic.ini"],
    },
    classifiers=[
        "Development Status :: 5 - Production/Stable",
    ],
)
