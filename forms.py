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
                       ], default='michael')
    tts_model = SelectField(
        'Conversion Mode',
        validators=[Optional()],  # no longer shown: Michael has no Fast/Quality mode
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

    def set_voice_choices(self, user):
        """After OpenAI's TTS models shut down (Jan 6, 2027) Michael is the only voice.

        He is offered only to accounts allowed to use him (see mac_voice); everyone
        else gets no choices, so the server rejects any posted voice. He is the
        default, and the Fast/Quality mode no longer applies.
        """
        from mac_voice import MICHAEL, MICHAEL_LABEL, allowed_for
        self.voice.choices = [(MICHAEL, MICHAEL_LABEL)] if allowed_for(user) else []
        if self.voice.choices and not self.is_submitted():
            self.voice.data = MICHAEL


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
