from rest_framework import serializers


class AppPlatformVersionSerializer(serializers.Serializer):
    min_version = serializers.CharField(help_text="Oldest build still allowed to run, as MAJOR.MINOR.PATCH.")
    latest_version = serializers.CharField(help_text="Newest build in the store, as MAJOR.MINOR.PATCH.")


class AppVersionSerializer(serializers.Serializer):
    ios = AppPlatformVersionSerializer()
    android = AppPlatformVersionSerializer()
