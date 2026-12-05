from flask_wtf import FlaskForm
from wtforms import (
    BooleanField,
    PasswordField,
    RadioField,
    SelectField,
    StringField,
    SubmitField,
    TextAreaField,
)
from wtforms.validators import DataRequired, Email, EqualTo, ValidationError, Length
from models import (
    DEFAULT_CONVERSION_RETENTION_DAYS,
    RETENTION_POLICY_CHOICES,
    TTS_MODEL_CHOICES,
    TTS_MODEL_FAST,
    User,
)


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
    voice = SelectField('Voice', validators=[DataRequired()], 
                       choices=[
                           ('onyx', 'Onyx - Professional and versatile (Default)'),
                           ('alloy', 'Alloy - Versatile, neutral gender voice'),
                           ('echo', 'Echo - Deeper, announcer-like voice'),
                           ('fable', 'Fable - Smooth narrative voice'),
                           ('nova', 'Nova - Warm and pleasant'),
                           ('shimmer', 'Shimmer - Clear, bright, and engaging')
                       ], default='onyx')
    tts_model = SelectField(
        'Conversion Mode',
        validators=[DataRequired()],
        choices=TTS_MODEL_CHOICES,
        default=TTS_MODEL_FAST,
    )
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
    feed_id = SelectField('Podcast feed', coerce=int, validators=[DataRequired()])
    release_mode = RadioField(
        'Release',
        choices=[('now', 'Publish now'), ('schedule', 'Schedule')],
        default='now',
        validators=[DataRequired()],
    )
    release_at = StringField('Release date and time (Pacific)')
    is_recurring = BooleanField('Repeat annually')
    approve_public = BooleanField(
        'I approve making this audio available to anyone with its link',
        validators=[DataRequired(message='Approve link access to publish this audio.')],
    )
    submit = SubmitField('Publish')


class PodcastRetryForm(FlaskForm):
    """CSRF-protected button to finish a publication that uploaded but did not register."""
    submit = SubmitField('Retry')
