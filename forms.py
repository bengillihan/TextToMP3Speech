from flask_wtf import FlaskForm
from wtforms import (
    BooleanField,
    HiddenField,
    IntegerField,
    PasswordField,
    RadioField,
    SelectField,
    StringField,
    SubmitField,
    TextAreaField,
)
from wtforms.validators import DataRequired, Email, EqualTo, InputRequired, Length, NumberRange, Optional, ValidationError
from models import (
    DEFAULT_CONVERSION_RETENTION_DAYS,
    RETENTION_POLICY_CHOICES,
    User,
)

from realtime_tts import DEFAULT_TTS_VOICE, TTS_VOICE_CHOICES, resolve_tts_voice


class LoginForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired()])
    password = PasswordField('Password', validators=[DataRequired()])
    submit = SubmitField('Login')


class RegistrationForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired(), Length(min=3, max=64)])
    email = StringField('Email', validators=[DataRequired(), Email(), Length(max=120)])
    password = PasswordField('Password', validators=[DataRequired(), Length(min=8)])
    password2 = PasswordField('Repeat Password', validators=[DataRequired(), EqualTo('password')])
    submit = SubmitField('Register')

    def validate_username(self, username):
        user = User.query.filter_by(username=username.data).first()
        if user is not None:
            raise ValidationError('Please use a different username.')

    def validate_email(self, email):
        user = User.query.filter_by(email=email.data).first()
        if user is not None:
            raise ValidationError('Please use a different email address.')


class ConversionForm(FlaskForm):
    title = StringField('Title', validators=[DataRequired(), Length(max=256)])
    text = TextAreaField('Text to convert', validators=[
        DataRequired(), 
        Length(max=100000, message="Text must be no more than 100,000 characters.")
    ])
    voice = SelectField(
        'Voice',
        validators=[DataRequired()],
        choices=TTS_VOICE_CHOICES,
        default=DEFAULT_TTS_VOICE,
        validate_choice=False,  # Previously opened forms may post a retired voice.
    )

    def validate_voice(self, voice):
        try:
            resolve_tts_voice(voice.data)
        except ValueError as exc:
            raise ValidationError('Please select a supported voice.') from exc

    retention_policy = SelectField(
        'Storage',
        validators=[DataRequired()],
        choices=RETENTION_POLICY_CHOICES,
        default=str(DEFAULT_CONVERSION_RETENTION_DAYS),
    )
    submit = SubmitField('Convert to Speech')


class PodcastPublishForm(FlaskForm):
    """Publish a finished conversion to a PodcastPal feed.

    Feed choices are loaded from PodcastPal per request (the server enforces
    which feeds are allowed; this list is only a convenience).
    """
    title = StringField('Episode title', validators=[DataRequired(), Length(max=200)])
    description = TextAreaField('Description', validators=[Length(max=4000)])
    # 0 is the "Create new feed..." sentinel; real feed ids are positive.
    feed_id = SelectField('Podcast feed', coerce=int, validators=[InputRequired()])
    release_mode = RadioField(
        'Release',
        choices=[('now', 'Publish now'), ('schedule', 'Schedule')],
        default='now',
        validators=[DataRequired()],
    )
    release_at = StringField('Release date and time (Pacific)')
    is_recurring = BooleanField('Repeat annually')
    # Only used by the "Create new feed..." option. Creating a feed never publishes.
    new_feed_name = StringField('Feed name', validators=[Length(max=200)])
    new_feed_description = TextAreaField('Feed description', validators=[Length(max=4000)])
    new_feed_retention = IntegerField('Keep episodes in the feed for (days)', default=30,
                                      validators=[Optional(), NumberRange(min=1, max=3650)])
    feed_creation_id = HiddenField()
    action = HiddenField(default='publish')
    approve_public = BooleanField(
        'I approve making this audio available to anyone with its link',
        validators=[DataRequired(message='Approve link access to publish this audio.')],
    )
    submit = SubmitField('Publish')


class PodcastFeedCreateForm(FlaskForm):
    """Validates only the new-feed fields (plus CSRF) so creating a feed doesn't
    require the episode's release or approval fields."""
    new_feed_name = StringField('Feed name', validators=[DataRequired(), Length(max=200)])
    new_feed_description = TextAreaField('Feed description', validators=[Length(max=4000)])
    new_feed_retention = IntegerField('Keep episodes in the feed for (days)', default=30,
                                      validators=[InputRequired(), NumberRange(min=1, max=3650)])
    feed_creation_id = HiddenField(validators=[DataRequired(), Length(min=36, max=36)])


class PodcastRetryForm(FlaskForm):
    """CSRF-protected button to finish a publication that uploaded but did not register."""
    submit = SubmitField('Retry')
